"""Screen sharing of the controlled computer, over a peer to peer WebRTC link.

The add-on itself never encodes or decodes video. It opens a Chromium browser
window on a page it serves on the loopback interface, and that page owns the
WebRTC session: it captures the screen on the controlled computer and displays it
on the controlling one. NVDA only carries the signalling needed to set that link
up, through the relay both computers are already connected to.

The browser was chosen over a Python stack for two reasons. A WebRTC stack such as
aiortc cannot be vendored in the add-on, because NVDA ships three different Python
ABIs and no wheel exists for the oldest one. Video encoding in the same process as
NVDA would also compete with speech for the interpreter lock, which is
unacceptable for a screen reader. Microsoft Edge is already installed on every
supported version of Windows, updates itself, and encodes in hardware; Chrome and
Brave are accepted in its place.

Everything here degrades gracefully. When no such browser is installed, or when
screen sharing is turned off in the configuration, :func:`is_available` returns
False, the feature is never announced, and the add-on behaves exactly as before.
"""

import threading
import time
from logging import getLogger

import wx

import addonHandler
import gui
import ui

from . import audio_bridge, capabilities, configuration, edge_engine
from .transport import TransportEvents

logger = getLogger("screen_share")

try:
	import audioDucking
	# Under its own name: `configuration` next to it is the configuration of the
	# add-on, and the two would be far too easy to mistake for one another.
	import config as nvda_config
except ImportError:
	logger.debug("This NVDA has no audio ducking of its own", exc_info=True)
	audioDucking = None
	nvda_config = None

try:
	import synthDriverHandler
	from speech import extensions as speech_extensions
	#: Whether NVDA tells add-ons when the synthesiser starts and finishes speaking.
	#: Both halves are needed: without the second, the sound would be turned down for
	#: the first word of the session and never turned back up. These notifications
	#: arrived long after the oldest NVDA this add-on supports, so their absence is a
	#: normal state and simply means the sound is never lowered.
	HAS_SPEECH_NOTIFICATIONS = hasattr(speech_extensions, "pre_speech") and hasattr(
		synthDriverHandler, "synthDoneSpeaking"
	)
except ImportError:
	logger.debug("This NVDA does not report what the synthesiser is doing", exc_info=True)
	synthDriverHandler = None
	speech_extensions = None
	HAS_SPEECH_NOTIFICATIONS = False

try:
	addonHandler.initTranslation()
except addonHandler.AddonError:
	logger.warning("Unable to initialise translations. This may be because the addon is running from NVDA scratchpad.")

#: Role played by this computer during a session.
ROLE_PUBLISHER = "publisher"  # The controlled computer, which captures its screen.
ROLE_VIEWER = "viewer"  # The controlling computer, which displays the picture.

#: States a session goes through.
STATE_IDLE = "idle"
STATE_REQUESTING = "requesting"  # A request was sent, the peer has not answered yet.
STATE_CONNECTING = "connecting"  # Both sides agreed, the WebRTC link is being set up.
STATE_ACTIVE = "active"  # Pictures are flowing.

#: Signalling messages exchanged between the two clients.
MSG_REQUEST = "screen_share_request"
MSG_RESPONSE = "screen_share_response"
MSG_STOP = "screen_share_stop"
#: Sent by the controlled computer when it can no longer capture its sound, so that
#: a session which also carries a picture keeps it rather than ending. A peer built
#: before this message ignores it, and hears silence as it used to.
MSG_AUDIO_STOPPED = "screen_share_audio_stopped"
MSG_OFFER = "webrtc_offer"
MSG_ANSWER = "webrtc_answer"
MSG_CANDIDATE = "webrtc_candidate"

#: Message asking the relay for temporary TURN credentials.
MSG_TURN_CREDENTIALS = "turn_credentials"

#: Longest session description or ICE candidate accepted from a peer. A malicious
#: or broken peer must not be able to make the engine allocate unbounded memory.
MAX_SIGNALING_PAYLOAD = 64 * 1024

#: Bounds and step of the volume the remote sound is played at here, as a percentage
#: of what the controlled computer plays. Ten steps is coarse enough to cross the
#: range in a few keystrokes and fine enough to settle a video under a synthesiser.
AUDIO_VOLUME_MIN = 0
AUDIO_VOLUME_MAX = 100
AUDIO_VOLUME_STEP = 10

#: What the remote sound is turned down to while the synthesiser speaks over it, as
#: a fraction of the volume its user chose. Low enough for words to come through a
#: song, and deliberately not silence: someone asking what a machine is playing
#: needs to keep hearing it while they are being told about it.
DUCKED_RATIO = 0.2

#: How long the sound stays down after the synthesiser has finished, so that a run
#: of short utterances does not make it pump up and down between every one of them.
DUCK_RELEASE_DELAY = 0.35

#: Longest the sound stays down without the synthesiser saying it has finished. Every
#: synthesiser shipped with NVDA sends that notification, but one which does not
#: would otherwise leave the sound down for the rest of the session.
DUCK_HOLD_LIMIT = 10.0

#: Attempts made at getting the native capture back before the sound is given up on,
#: and how long is left between one and the next so that a helper which cannot start
#: is not started again as fast as it fails.
AUDIO_RECOVERY_LIMIT = 3
AUDIO_RECOVERY_DELAY = 2000



def is_enabled():
	"""Whether the user left screen sharing turned on."""
	try:
		return bool(configuration.get_config()["screen_share"]["enabled"])
	except Exception:
		logger.debug("Unable to read the screen sharing configuration", exc_info=True)
		return False


def is_available():
	"""Whether this installation can take part in a screen sharing session."""
	return is_enabled() and edge_engine.is_available()


def is_audio_share_allowed():
	"""Whether this computer accepts to let the sound it plays be heard remotely.

	Sharing sound is not the same promise as sharing a picture. What a computer plays
	carries the other side of a telephone call, a video someone is watching or a voice
	message, none of which the person watching a screen would otherwise get. It
	therefore has a setting of its own, and its own question to the user.

	The browser is still what captures and encodes, so this can only be offered where
	screen sharing itself is usable.
	"""
	if not is_available():
		return False
	try:
		return bool(configuration.get_config()["screen_share"]["share_audio"])
	except Exception:
		logger.debug("Unable to read the audio sharing configuration", exc_info=True)
		return False


def audio_volume():
	"""How loud the sound of the controlled computer is played here, as a percentage.

	This is the volume of that sound alone, on this computer. Nothing on the far end
	moves, and neither does the volume of anything else played here: a user who turns
	a remote video down keeps their own synthesiser exactly where it was.
	"""
	try:
		return clamp_audio_volume(int(configuration.get_config()["screen_share"]["audio_volume"]))
	except Exception:
		logger.debug("Unable to read the remote sound volume", exc_info=True)
		return AUDIO_VOLUME_MAX


def set_audio_volume(value):
	"""Remember the volume the remote sound is played at, for the sessions to come."""
	try:
		settings = configuration.get_config()
		settings["screen_share"]["audio_volume"] = clamp_audio_volume(value)
		settings.write()
	except Exception:
		logger.debug("Unable to save the remote sound volume", exc_info=True)


def clamp_audio_volume(value):
	return max(AUDIO_VOLUME_MIN, min(AUDIO_VOLUME_MAX, int(value)))


def nvda_ducks_every_application():
	"""Whether NVDA is already asking Windows to turn other applications down.

	NVDA has an audio ducking of its own: it tells Windows, through the accessibility
	utility state, to hold every other application down while it speaks. The browser
	playing the remote sound is one of those applications, so where that is on there
	is nothing left for this add-on to do — and doing it a second time would take the
	sound to a twenty-fifth of itself.

	No ducking has been mode zero since the setting existed, which is what is compared
	here rather than an enumeration that has not always been one.
	"""
	if audioDucking is None or nvda_config is None:
		return False
	try:
		if not audioDucking.isAudioDuckingSupported():
			return False
		return int(nvda_config.conf["audio"]["audioDuckingMode"]) != 0
	except Exception:
		logger.debug("Unable to read the NVDA audio ducking mode", exc_info=True)
		return False


def is_audio_ducking_enabled():
	"""Whether the remote sound steps aside while NVDA speaks over it.

	Speech and a shared sound compete for the same ears. A synthesiser at the same
	level as a film is hard work to follow, and turning the film down by hand for
	every announcement is not something anyone will do.

	NVDA does this for every application at once, but only for an installed copy
	running with UI access, and only when its user turned it on, which is not the
	default. What is done here touches the sound of the other computer alone and
	nothing else this one is playing, so it is worth having even where NVDA could
	duck everything — but not at the same time as it.

	Read on each utterance rather than once a session, so that clearing the option,
	or turning the ducking of NVDA on, is heard straight away.
	"""
	if not HAS_SPEECH_NOTIFICATIONS or nvda_ducks_every_application():
		return False
	try:
		return bool(configuration.get_config()["screen_share"]["duck_audio_while_speaking"])
	except Exception:
		logger.debug("Unable to read the sound ducking configuration", exc_info=True)
		return True


def is_input_control_allowed():
	"""Whether this computer accepts to be driven with the remote mouse.

	Sharing the screen and lending the mouse are a single permission: someone watching
	this screen almost always needs to point at something on it. The answer therefore
	comes from the very same setting, read through :mod:`mouse_control` which also uses
	it when no picture is shared at all.
	"""
	from . import mouse_control
	return mouse_control.is_remote_input_allowed()


def _capture_settings():
	try:
		section = configuration.get_config()["screen_share"]
		return {
			"max_fps": int(section["max_fps"]),
			"max_width": int(section["max_width"]),
			"quality": str(section["quality"]),
		}
	except Exception:
		logger.debug("Unable to read the capture settings", exc_info=True)
		return {"max_fps": 15, "max_width": 1600, "quality": "balanced"}


class _DuckReleaser:
	"""One thread which brings the sound back at a deadline that keeps moving.

	The synthesiser starting and stopping is a hot path: NVDA speaks and cancels on
	every keystroke, and whatever runs there sits between a key being pressed and the
	letter being heard. So the deadline is simply moved, under a condition, rather
	than a timer being started and thrown away for each of those events.

	The thread is created on the first use and then waits, costing nothing, for the
	rest of the session.
	"""

	def __init__(self, release):
		self._release = release
		self._condition = threading.Condition()
		self._deadline = None
		self._thread = None

	def arm(self, delay):
		"""Release that many seconds from now, in place of any deadline already set."""
		with self._condition:
			self._deadline = time.monotonic() + delay
			self._condition.notify_all()
			if self._thread is None:
				self._thread = threading.Thread(target=self._run, name="screen_share_duck", daemon=True)
				self._thread.start()

	def cancel(self):
		with self._condition:
			self._deadline = None
			self._condition.notify_all()

	def _run(self):
		while True:
			with self._condition:
				deadline = self._deadline
				if deadline is None:
					self._condition.wait()
					continue
				left = deadline - time.monotonic()
				if left > 0:
					self._condition.wait(left)
					continue
				self._deadline = None
			self._release()


class ScreenShareManager:
	"""Drive a screen sharing session and carry its signalling over the relay."""

	def __init__(self, transport, negotiator, role):
		self.transport = transport
		self.negotiator = negotiator
		self.role = role
		self.state = STATE_IDLE
		#: Identifier of the peer this session is held with.
		self.peer_id = None
		self.helper = edge_engine.EdgeEngine(self._handle_helper_event, self._handle_helper_exit)
		#: Native capture of the sound of this computer with NVDA left out of it. Used
		#: when this computer is the one sharing; falls back to the browser capture,
		#: which cannot leave NVDA out, when the helper or the Windows build is missing.
		self.audio_helper = audio_bridge.AudioBridge()
		#: Whether the sound arriving in this session is free of the remote NVDA. When
		#: it is not, the forwarded speech has to be silenced or everything is said
		#: twice; when it is, the speech keeps coming through the relay, which is both
		#: faster and rendered with the settings of whoever is listening.
		self.audio_excludes_nvda = False
		#: Whether the remote sound is currently stepped aside for the synthesiser, and
		#: the timer which will bring it back. Both are only ever touched on the side
		#: which listens.
		self.audio_ducked = False
		self._duck_releaser = _DuckReleaser(self._release_duck)
		self._listening_to_speech = False
		#: Attempts already made at getting the native capture back in this session.
		self._audio_recovery_attempts = 0
		#: Whether the link dropped without the session ending. A WebRTC connection can
		#: sit in that state for tens of seconds before it either recovers or gives up,
		#: and no media flows meanwhile.
		self.audio_interrupted = False
		#: ICE servers given by the relay, used as a fallback when a direct link fails.
		self.ice_servers = []
		#: Whether the peer agreed, for this session, to be driven with the mouse.
		self.input_allowed = False
		#: What this session was asked to carry. Set as soon as the request goes out, so
		#: that a second keystroke acts on what the user just asked for rather than on
		#: what the far end has not had time to answer yet.
		self.video_requested = False
		self.audio_requested = False
		#: What it actually carries, once the far end has said so.
		self.video_active = False
		self.audio_active = False
		#: Set by the session, so that sound arriving from the controlled computer can
		#: silence the speech that computer also forwards. Left None on the controlled side.
		self.local_machine = None
		#: Set by the controlled session, so that accepting to share this screen also
		#: hands the mouse over without asking a second question.
		self.input_receiver = None
		callbacks = transport.callback_manager
		callbacks.register_callback("msg_" + MSG_REQUEST, self.handle_request)
		callbacks.register_callback("msg_" + MSG_RESPONSE, self.handle_response)
		callbacks.register_callback("msg_" + MSG_STOP, self.handle_stop)
		callbacks.register_callback("msg_" + MSG_AUDIO_STOPPED, self.handle_audio_stopped)
		callbacks.register_callback("msg_" + MSG_OFFER, self.handle_offer)
		callbacks.register_callback("msg_" + MSG_ANSWER, self.handle_answer)
		callbacks.register_callback("msg_" + MSG_CANDIDATE, self.handle_candidate)
		callbacks.register_callback("msg_" + MSG_TURN_CREDENTIALS, self.handle_turn_credentials)
		# Both ends need the ICE servers before a session begins, and the controlled one
		# has no time to ask for them once a request arrives, so they are fetched as soon
		# as the channel is joined.
		callbacks.register_callback(TransportEvents.CONNECTED, self._on_connected)
		# A session cannot outlive the link it is signalled over.
		callbacks.register_callback(TransportEvents.DISCONNECTED, self.terminate)

	# Session control.

	def _on_connected(self):
		if is_available():
			self._request_turn_credentials()

	@property
	def active(self):
		return self.state != STATE_IDLE

	def toggle(self):
		"""Start or stop watching the screen of the controlled computer.

		Returns a message to report to the user.
		"""
		if self.role != ROLE_VIEWER:
			# The controlled computer chooses nothing here: it can only end a session it
			# accepted. Asking for one is the business of the computer being helped.
			return self._end_from_publisher()
		if self.video_requested:
			# Sound the user asked for separately is not theirs to lose here, so only the
			# picture goes away while some is still arriving.
			if self.audio_requested:
				return self._restart(want_video=False, want_audio=True)
			self.stop()
			# Translators: message spoken when screen sharing is turned off
			return _("Screen sharing stopped")
		return self._restart(want_video=True, want_audio=self.audio_requested)

	def toggle_audio(self):
		"""Start or stop hearing what the controlled computer plays.

		Returns a message to report to the user.
		"""
		if self.role != ROLE_VIEWER:
			return self._end_from_publisher()
		if self.audio_requested:
			if self.video_requested:
				return self._restart(want_video=True, want_audio=False)
			self.stop()
			# Translators: message spoken when the sound of the controlled computer is turned off
			return _("Remote sound stopped")
		return self._restart(want_video=self.video_requested, want_audio=True)

	def adjust_audio_volume(self, steps):
		"""Turn the sound coming from the controlled computer up or down by so many steps.

		The setting is remembered, so it can be moved before a session begins and the
		next one starts where the last one was left. Returns a message to report.
		"""
		if self.role != ROLE_VIEWER:
			# Translators: message spoken when the volume of the remote sound is changed on the wrong computer
			return _("The volume of the remote sound can only be set on the controlling computer")
		volume = clamp_audio_volume(audio_volume() + steps * AUDIO_VOLUME_STEP)
		set_audio_volume(volume)
		self._send_audio_volume()
		# Translators: reports the volume the sound of the controlled computer is played at, as a percentage
		return _("Remote sound {volume} percent").format(volume=volume)

	def _send_audio_volume(self):
		"""Tell the page how loud to play what arrives."""
		if self.role != ROLE_VIEWER or self.state == STATE_IDLE:
			return
		self.helper.send(command="volume", value=self._playback_volume())

	def _playback_volume(self):
		"""The fraction of the original sound the page must play."""
		level = audio_volume() / 100.0
		if self.audio_ducked:
			level *= DUCKED_RATIO
		return round(level, 3)

	# Stepping the sound aside while the synthesiser speaks.

	def _listen_to_speech(self, listen):
		"""Follow, or stop following, what the synthesiser of this computer is doing."""
		if listen == self._listening_to_speech or not HAS_SPEECH_NOTIFICATIONS:
			return
		try:
			if listen:
				speech_extensions.pre_speech.register(self._on_speech_started)
				speech_extensions.speechCanceled.register(self._on_speech_finished)
				synthDriverHandler.synthDoneSpeaking.register(self._on_speech_finished)
			else:
				speech_extensions.pre_speech.unregister(self._on_speech_started)
				speech_extensions.speechCanceled.unregister(self._on_speech_finished)
				synthDriverHandler.synthDoneSpeaking.unregister(self._on_speech_finished)
		except Exception:
			logger.exception("Unable to follow what the synthesiser is doing")
			return
		self._listening_to_speech = listen
		if not listen:
			self._duck_releaser.cancel()
			self._set_ducked(False)

	def _on_speech_started(self, **kwargs):
		"""The synthesiser is about to speak: get the remote sound out of its way.

		Called on whichever thread asked for the speech, which is why nothing here
		touches the user interface: the command goes straight into the mailbox the page
		polls, and a poll held open picks it up at once.
		"""
		if not is_audio_ducking_enabled():
			# Cleared while the sound was down. Bring it back rather than wait for the
			# safety timer, so the option is heard to take effect.
			if self.audio_ducked:
				self._duck_releaser.cancel()
				self._set_ducked(False)
			return
		self._duck_releaser.arm(DUCK_HOLD_LIMIT)
		self._set_ducked(True)

	def _on_speech_finished(self, **kwargs):
		"""It has finished, or was cut short: bring the sound back, after a breath."""
		if self.audio_ducked:
			self._duck_releaser.arm(DUCK_RELEASE_DELAY)

	def _release_duck(self):
		self._set_ducked(False)

	def _set_ducked(self, ducked):
		ducked = bool(ducked) and self.audio_active
		if ducked == self.audio_ducked:
			return
		self.audio_ducked = ducked
		self._send_audio_volume()

	def _end_from_publisher(self):
		"""End the session from the computer which is being watched or listened to."""
		if not self.active:
			# Translators: message spoken when screen sharing is requested from the wrong computer
			return _("Screen sharing can only be started from the controlling computer")
		# Read before stopping, which clears both.
		sharing_audio = self.audio_requested
		sharing_video = self.video_requested
		self.stop()
		if sharing_audio and not sharing_video:
			# Translators: message spoken when the sound of the controlled computer is turned off
			return _("Remote sound stopped")
		# Translators: message spoken when screen sharing is turned off
		return _("Screen sharing stopped")

	def _restart(self, want_video, want_audio):
		"""Ask for a session carrying exactly these two streams.

		Adding sound to a session, or taking the picture away from one, is done by asking
		for a new session rather than by renegotiating the one in progress. The controlled
		computer then gets to answer the question which matches what is really being asked
		of it, which it could not do if the streams changed underneath it.
		"""
		if self.active:
			self.stop()
		return self.start(want_video=want_video, want_audio=want_audio)

	def start(self, want_video=True, want_audio=False):
		"""Ask the controlled computer for a session. Returns a message to report."""
		if self.role != ROLE_VIEWER:
			# Translators: message spoken when screen sharing is requested from the wrong computer
			return _("Screen sharing can only be started from the controlling computer")
		if not is_available():
			# Translators: message spoken when screen sharing cannot run on this computer
			return _("Screen sharing is not available on this computer")
		if not want_video and not want_audio:
			self.stop()
			# Translators: message spoken when screen sharing is turned off
			return _("Screen sharing stopped")
		peers = self.negotiator.peers_supporting(capabilities.FEATURE_SCREEN_SHARE)
		if not peers:
			# Translators: message spoken when the other computer cannot share its screen
			return _("The other computer does not support screen sharing")
		if want_audio and not self.negotiator.peers_supporting(capabilities.FEATURE_AUDIO_SHARE):
			if not want_video:
				# Translators: message spoken when the other computer cannot send the sound it plays
				return _("The other computer does not support sending its sound")
			want_audio = False
		self.peer_id = peers[0]
		self.state = STATE_REQUESTING
		self.video_requested = want_video
		self.audio_requested = want_audio
		# The relay only hands out TURN credentials to clients which asked for them,
		# and they expire, so they are requested for each session rather than kept.
		self._request_turn_credentials()
		# Seeing a screen without being able to point at it is of little use, so the mouse
		# is always asked for. The controlled computer alone decides whether to grant it.
		# There is nothing to point at when only the sound was asked for.
		self._send(
			MSG_REQUEST,
			allow_input=want_video,
			want_video=want_video,
			want_audio=want_audio,
		)
		if not want_video:
			# Translators: message spoken when the sound of the controlled computer has been requested
			return _("Remote sound requested")
		if want_audio:
			# Translators: message spoken when screen sharing with sound has been requested
			return _("Screen sharing with sound requested")
		# Translators: message spoken when screen sharing has been requested
		return _("Screen sharing requested")

	def _set_audio_active(self, active):
		"""Record that sound is or is no longer flowing, and silence forwarded speech.

		Whether the speech has to be silenced depends on how the far end captured its
		sound. Captured by the browser, that sound contains its own NVDA, and announcing
		the speech forwarded on top of it says everything twice a fraction of a second
		apart, which is worse than either on its own. Captured by the native helper, NVDA
		is left out, and the forwarded speech is then the better of the two: it arrives
		without the delay of the audio stream, and is spoken with the synthesiser, voice
		and rate of whoever is listening rather than those of the far end.

		The speech is always restored when the sound stops, whatever ended the session.
		"""
		self.audio_active = bool(active)
		if not self.audio_active:
			self.audio_interrupted = False
		# Only the computer which plays the sound has any reason to step it aside.
		self._listen_to_speech(self.audio_active and self.role == ROLE_VIEWER)
		self._apply_speech_muting()

	def _apply_speech_muting(self):
		"""Silence or restore the forwarded speech, from the current state of the session."""
		if self.local_machine is None:
			return
		mute = self.audio_active
		if mute and self.audio_excludes_nvda:
			mute = False
		if mute and self.audio_interrupted:
			# No sound is arriving, so there is nothing left to say twice, and the
			# forwarded speech is the only thing still telling this user what the other
			# computer is doing. Silencing it here would leave them with neither.
			mute = False
		if mute:
			try:
				mute = bool(configuration.get_config()["screen_share"]["mute_remote_speech_with_audio"])
			except Exception:
				logger.debug("Unable to read the remote speech setting", exc_info=True)
				mute = True
		self.local_machine.audio_streaming = mute

	def _handle_interruption(self):
		"""The link dropped without the session ending: hand the speech back.

		A connection which goes to "disconnected" has not failed. The browser often
		recovers on its own, so tearing the session down would be wrong. But no media
		flows meanwhile, and that state can last tens of seconds before it turns into a
		failure, which is long enough for someone relying on the sound to be left with
		nothing at all and no idea why.
		"""
		if not self.active or self.audio_interrupted:
			return
		self.audio_interrupted = True
		self._apply_speech_muting()
		if self.audio_active:
			# Translators: message spoken when the sound of the watched computer stops arriving
			ui.message(_("Sound interrupted"))

	# Keeping the native capture alive.

	def _handle_audio_lost(self):
		"""The native capture stopped feeding the page: start another one.

		The page keeps the track it built out of those samples, so there is nothing to
		renegotiate: a new helper feeds the very same node, and the far end sees a track
		which merely went quiet for a moment. Until then the page plays silence, which
		is what an unnoticed death of the helper used to leave for good.
		"""
		if not self.active or self.role != ROLE_PUBLISHER or not self.audio_requested:
			return
		if self._audio_recovery_attempts >= AUDIO_RECOVERY_LIMIT:
			self._give_up_on_audio()
			return
		self._audio_recovery_attempts += 1
		logger.warning(
			"The audio capture helper stopped; attempt %d of %d at starting it again",
			self._audio_recovery_attempts,
			AUDIO_RECOVERY_LIMIT,
		)
		wx.CallLater(AUDIO_RECOVERY_DELAY, self._restart_audio_capture)

	def _restart_audio_capture(self):
		if not self.active or self.role != ROLE_PUBLISHER or not self.audio_requested:
			return
		self.audio_helper.stop()
		url = self.audio_helper.start(self.helper.origin)
		if url is None:
			self._give_up_on_audio()
			return
		self.helper.send(command="audio_source", url=url)

	def _handle_audio_restored(self):
		"""The page is being fed again, so the next failure starts from a clean count."""
		self._audio_recovery_attempts = 0
		logger.warning("The sound of this computer is being captured again")

	def _give_up_on_audio(self):
		"""The sound of this computer cannot be captured any more. Say so, and stop it.

		A session which was only ever about the sound has nothing left to carry, so it
		ends. One which also shows a screen keeps showing it: taking the picture away
		from someone being helped, because the sound failed, would cost them more than
		the sound was worth. The other computer is told either way, so that it hears why
		rather than an unexplained silence.
		"""
		logger.warning("Giving up on capturing the sound of this computer")
		self.audio_helper.stop()
		if not self.video_requested:
			self.stop()
		else:
			self.audio_requested = False
			self._set_audio_active(False)
			self._send(MSG_AUDIO_STOPPED)
		# Translators: message spoken on the controlled computer when its sound can no longer be captured
		ui.message(_("The sound of this computer is no longer being shared"))

	def handle_audio_stopped(self, origin=None, **kwargs):
		"""The controlled computer can no longer capture its sound.

		Only the sound goes; a session which also carries a picture keeps showing it.
		The forwarded speech comes back with it, since there is no longer a stream it
		could be heard twice over.
		"""
		if not self._accept_from(origin) or origin != self.peer_id:
			return
		if not self.audio_active:
			return
		self.audio_requested = False
		self.audio_excludes_nvda = False
		self._set_audio_active(False)
		# Translators: message spoken when the other computer can no longer send its sound
		ui.message(_("The other computer stopped sending its sound"))

	def stop(self, notify_peer=True):
		"""End the current session, telling the peer about it unless it asked for it."""
		if not self.active:
			return
		if notify_peer and self.peer_id is not None:
			self._send(MSG_STOP)
		self.state = STATE_IDLE
		self.peer_id = None
		self.ice_servers = []
		self.input_allowed = False
		self.video_requested = False
		self.audio_requested = False
		self.video_active = False
		self._set_audio_active(False)
		self.audio_excludes_nvda = False
		self.audio_interrupted = False
		self._audio_recovery_attempts = 0
		self.audio_helper.stop()
		self.helper.stop()

	def terminate(self):
		"""Release everything, when the session or NVDA itself is going away."""
		self.stop(notify_peer=False)

	# Signalling received from the peer.

	def handle_request(self, origin=None, allow_input=False, want_video=True, want_audio=False, **kwargs):
		"""The controlling computer asks this one for its screen, its sound, or both.

		A controlling computer built before sound was carried names neither stream, so
		the picture is what a request without them asks for.
		"""
		if not self._accept_from(origin):
			return
		if self.role != ROLE_PUBLISHER or not is_available():
			self._refuse(origin, "unavailable")
			return
		if self.active:
			self._refuse(origin, "busy")
			return
		send_video = bool(want_video)
		# Sound is only ever sent when this computer allows it, whatever was asked for.
		send_audio = bool(want_audio) and is_audio_share_allowed()
		if not send_video and not send_audio:
			# Either nothing was asked for, or the only thing asked for was refused here.
			self._refuse(origin, "unavailable")
			return
		# Remote input is only ever granted when this computer allows it, whatever the
		# controlling computer asked for, and there is nothing to point at without a picture.
		allow_input = bool(allow_input) and send_video and is_input_control_allowed()
		# The relay only hands out ICE servers to clients which asked for them, and stop()
		# drops the ones the previous session used. Without this, every session after the
		# first negotiates on local addresses alone, which only ever links up two computers
		# already on the same network. The question asked below leaves ample time for the
		# answer to come back.
		self._request_turn_credentials()
		wx.CallAfter(self._ask_permission, origin, allow_input, send_video, send_audio)

	def _ask_permission(self, origin, allow_input, send_video, send_audio):
		if send_video and send_audio and allow_input:
			# Translators: question asked before this screen and this sound are shared, with mouse control
			question = _("Do you want to share your screen and your sound? The controlling computer will see this screen, hear everything this computer plays, and will be able to use its mouse.")
		elif send_video and send_audio:
			# Translators: question asked before this screen and this sound are shared
			question = _("Do you want to share your screen and your sound? The controlling computer will see this screen and hear everything this computer plays.")
		elif send_audio:
			# Translators: question asked before the sound of this computer is shared
			question = _("Do you want to share your sound? The controlling computer will hear everything this computer plays, including calls and videos.")
		elif allow_input:
			# Translators: question asked before this screen is shared, with mouse control
			question = _("Do you want to share your screen? The controlling computer will see this screen and will be able to use its mouse.")
		else:
			# Translators: question asked before this screen is shared
			question = _("Do you want to share your screen? The controlling computer will see this screen.")
		if send_audio and not send_video:
			# Translators: title of the remote sound request dialog
			caption = _("Sound sharing request")
		else:
			# Translators: title of the screen sharing request dialog
			caption = _("Screen sharing request")
		answer = gui.messageBox(
			parent=gui.mainFrame,
			caption=caption,
			message=question,
			style=wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
		)
		if answer == wx.YES:
			self._accept_request(origin, allow_input, send_video, send_audio)
		else:
			self._refuse(origin, "declined")

	def _accept_request(self, origin, allow_input, send_video=True, send_audio=False):
		if self.active:
			# The user took long enough to answer that another session started.
			self._refuse(origin, "busy")
			return
		self.peer_id = origin
		self.state = STATE_CONNECTING
		try:
			self.helper.start(ROLE_PUBLISHER)
		except Exception:
			logger.exception("Unable to start the screen sharing video engine")
			self.state = STATE_IDLE
			self.peer_id = None
			self._refuse(origin, "unavailable")
			return
		if allow_input and self.input_receiver is not None:
			# The user has just answered the only question there is, so the mouse events
			# which follow must not open a second one.
			self.input_receiver.granted = True
		self.video_requested = send_video
		self.audio_requested = send_audio
		self.video_active = send_video
		self.audio_active = send_audio
		# Captured natively, the sound leaves NVDA out; captured by the browser it cannot.
		# Which one it is decides whether the watching computer has to silence the speech
		# this one forwards, so it is told, and an older peer which does not understand
		# the answer simply keeps silencing as before.
		audio_url = None
		if send_audio:
			audio_url = self.audio_helper.start(self.helper.origin)
			if audio_url is None:
				logger.debug("No native audio capture here, falling back to the browser")
		self._send(
			MSG_RESPONSE,
			accepted=True,
			allow_input=allow_input,
			video=send_video,
			audio=send_audio,
			audio_excludes_nvda=audio_url is not None,
		)
		self.helper.send(
			command="start",
			role=ROLE_PUBLISHER,
			allow_input=allow_input,
			ice_servers=self.ice_servers,
			send_video=send_video,
			send_audio=send_audio,
			audio_ws=audio_url,
			**_capture_settings()
		)
		if send_video and send_audio:
			# Translators: message spoken on the controlled computer when it starts sharing its screen and its sound
			ui.message(_("Sharing this screen and this sound"))
		elif send_audio:
			# Translators: message spoken on the controlled computer when it starts sharing its sound
			ui.message(_("Sharing this sound"))
		else:
			# Translators: message spoken on the controlled computer when it starts sharing its screen
			ui.message(_("Sharing this screen"))

	def _refuse(self, origin, reason):
		self._send(MSG_RESPONSE, target=origin, accepted=False, reason=reason)

	def handle_response(
		self,
		origin=None,
		accepted=False,
		allow_input=False,
		reason="",
		video=True,
		audio=False,
		audio_excludes_nvda=False,
		**kwargs,
	):
		"""The controlled computer answered our request.

		A controlled computer built before sound was carried names neither stream, and
		answers a picture, which is the only thing it could have been asked for. One
		built before the native capture existed says nothing about NVDA being left out
		of its sound, and the default of no is then the safe reading: the speech it
		forwards gets silenced, exactly as it used to be.
		"""
		if not self._accept_from(origin) or origin != self.peer_id:
			return
		if self.state != STATE_REQUESTING:
			return
		if not accepted:
			self.state = STATE_IDLE
			self.peer_id = None
			ui.message(_refusal_message(reason))
			return
		self.state = STATE_CONNECTING
		self.video_active = bool(video)
		try:
			# With no picture to put in it, the window has nothing to show and is kept
			# off screen, exactly as it is on the computer being listened to.
			self.helper.start(ROLE_VIEWER, has_picture=self.video_active)
		except Exception:
			logger.exception("Unable to start the screen sharing video engine")
			self.stop()
			# Translators: message spoken when the screen sharing window could not be opened
			ui.message(_("Unable to start screen sharing"))
			return
		self.input_allowed = bool(allow_input)
		self.audio_excludes_nvda = bool(audio_excludes_nvda)
		self._set_audio_active(audio)
		self.helper.send(
			command="start",
			role=ROLE_VIEWER,
			allow_input=self.input_allowed,
			ice_servers=self.ice_servers,
			receive_video=self.video_active,
			receive_audio=self.audio_active,
			volume=self._playback_volume(),
		)

	def handle_stop(self, origin=None, **kwargs):
		if not self._accept_from(origin) or origin != self.peer_id:
			return
		self.stop(notify_peer=False)
		# Translators: message spoken when the other computer ended screen sharing
		ui.message(_("Screen sharing ended"))

	def handle_offer(self, origin=None, sdp=None, **kwargs):
		self._forward_to_helper(origin, "offer", sdp=sdp)

	def handle_answer(self, origin=None, sdp=None, **kwargs):
		self._forward_to_helper(origin, "answer", sdp=sdp)

	def handle_candidate(self, origin=None, candidate=None, **kwargs):
		self._forward_to_helper(origin, "candidate", candidate=candidate)

	def handle_turn_credentials(self, ice_servers=None, **kwargs):
		"""The relay sent the temporary credentials of its TURN server."""
		if isinstance(ice_servers, list):
			self.ice_servers = ice_servers

	def _forward_to_helper(self, origin, kind, **payload):
		"""Hand a session description or an ICE candidate over to the video engine."""
		if not self._accept_from(origin) or origin != self.peer_id:
			return
		if self.state not in (STATE_CONNECTING, STATE_ACTIVE):
			return
		for value in payload.values():
			if not isinstance(value, str) or len(value) > MAX_SIGNALING_PAYLOAD:
				logger.warning("Discarding an oversized or malformed %s", kind)
				return
		self.helper.send(command=kind, **payload)

	def _accept_from(self, origin):
		"""Whether a signalling message really comes from an identified peer.

		The origin is stamped by the relay, so a client cannot claim to be another
		one. A message without an origin comes from a relay too old to be trusted
		for one to one delivery, and is therefore dropped.
		"""
		if origin is None:
			logger.debug("Discarding a screen sharing message without an origin")
			return False
		return True

	# Events coming from the video engine.

	def _handle_helper_event(self, event):
		kind = event.get("event")
		if kind == "offer":
			self._send(MSG_OFFER, sdp=event.get("sdp", ""))
		elif kind == "answer":
			self._send(MSG_ANSWER, sdp=event.get("sdp", ""))
		elif kind == "candidate":
			self._send(MSG_CANDIDATE, candidate=event.get("candidate", ""))
		elif kind == "input":
			self._forward_input(event)
		elif kind == "connected":
			self.state = STATE_ACTIVE
			if self.audio_interrupted:
				# Coming back from a passing cut rather than starting: the speech that
				# was handed back has to be held again, and announcing a start would
				# be wrong.
				self.audio_interrupted = False
				wx.CallAfter(self._apply_speech_muting)
				# Translators: message spoken when the screen sharing link comes back after a cut
				wx.CallAfter(ui.message, _("Connection restored"))
			else:
				# Translators: message spoken when the screen sharing picture starts flowing
				wx.CallAfter(ui.message, _("Screen sharing started"))
		elif kind == "interrupted":
			wx.CallAfter(self._handle_interruption)
		elif kind == "audio_lost":
			wx.CallAfter(self._handle_audio_lost)
		elif kind == "audio_restored":
			wx.CallAfter(self._handle_audio_restored)
		elif kind == "failed":
			logger.warning("Screen sharing failed: %s", event.get("reason", ""))
			wx.CallAfter(self._report_failure)
		elif kind == "closed":
			wx.CallAfter(self._handle_helper_exit)

	def _forward_input(self, event):
		"""Send a mouse event aimed at the picture to the computer being watched.

		The page reports positions as fractions of the picture, which are already the
		fractions of the virtual desktop the other computer expects, so the event
		travels as an ordinary mouse message and is applied by the very same code as
		the remote mouse used without any picture.
		"""
		from . import mouse_control
		if self.role != ROLE_VIEWER or not self.input_allowed:
			return
		if self.state not in (STATE_CONNECTING, STATE_ACTIVE):
			return
		action = event.get("t")
		if action not in (
			mouse_control.ACTION_MOVE,
			mouse_control.ACTION_BUTTON_DOWN,
			mouse_control.ACTION_BUTTON_UP,
			mouse_control.ACTION_WHEEL,
		):
			return
		payload = {"t": action}
		for name in ("x", "y"):
			value = event.get(name)
			if not isinstance(value, (int, float)) or isinstance(value, bool):
				return
			if not 0.0 <= value <= 1.0:
				return
			payload[name] = round(float(value), 5)
		if action in (mouse_control.ACTION_BUTTON_DOWN, mouse_control.ACTION_BUTTON_UP):
			button = event.get("b")
			if button not in mouse_control.BUTTONS:
				return
			payload["b"] = button
		elif action == mouse_control.ACTION_WHEEL:
			delta = event.get("d")
			if not isinstance(delta, int) or isinstance(delta, bool) or not delta:
				return
			limit = mouse_control.MAX_WHEEL_NOTCHES
			payload["d"] = max(-limit, min(limit, delta))
			payload["h"] = bool(event.get("h"))
		try:
			self.transport.send(type=mouse_control.MESSAGE_TYPE, **payload)
		except Exception:
			logger.exception("Unable to send a mouse event coming from the screen sharing window")
			return
		configuration.record_activity()

	def _handle_helper_exit(self):
		if not self.active:
			return
		self.stop()
		# Translators: message spoken when screen sharing stopped unexpectedly
		wx.CallAfter(ui.message, _("Screen sharing ended"))

	def _report_failure(self):
		self.stop()
		# Translators: message spoken when the screen sharing link could not be established
		ui.message(_("Unable to establish the screen sharing connection"))

	# Sending.

	def _request_turn_credentials(self):
		"""Ask the relay for the credentials of its TURN server.

		This one is answered by the relay itself, so it carries no target.
		"""
		try:
			self.transport.send(type=MSG_TURN_CREDENTIALS)
		except Exception:
			logger.exception("Unable to ask the relay for TURN credentials")

	def _send(self, message_type, target=None, **kwargs):
		"""Send a signalling message to the current peer, or to the relay itself.

		Unlike every other message of the protocol, these are delivered to a single
		client, which the relay picks from the target field.
		"""
		if target is None:
			target = self.peer_id
		try:
			self.transport.send(type=message_type, target=target, **kwargs)
		except Exception:
			logger.exception("Unable to send the %s screen sharing message", message_type)


def _refusal_message(reason):
	if reason == "declined":
		# Translators: message spoken when the other computer refused to share its screen
		return _("The other computer refused to share its screen")
	if reason == "busy":
		# Translators: message spoken when the other computer is already sharing its screen
		return _("The other computer is already sharing its screen")
	# Translators: message spoken when the other computer cannot share its screen
	return _("The other computer is unable to share its screen")
