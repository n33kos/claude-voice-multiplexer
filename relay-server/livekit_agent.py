"""LiveKit agent: manages per-session rooms, handles audio I/O, bridges to Claude sessions.

Each Claude session gets its own LiveKit room. When a session registers, the agent
joins that room. When a phone client connects to a session, the agent in that room:
1. Receives audio frames via AudioStream
2. Buffers audio and runs VAD to detect end-of-speech
3. Sends buffered audio to Whisper for transcription
4. Forwards transcribed text to the connected Claude session
5. Receives Claude's response text
6. Synthesizes speech with Kokoro
7. Publishes TTS audio back to the room
"""

import asyncio
import collections
import gc
import io
import re
import struct
import time
from typing import Optional

import numpy as np
from livekit import api, rtc

import audio as audio_pipeline
from speech_stream import BYTES_PER_SAMPLE, SpeechEmitter
from phonemes import phonemizer
from replacements import apply_inbound, apply_outbound
from tts_sanitize import sanitize_for_tts
from config import (
    LIVEKIT_URL,
    LIVEKIT_API_KEY,
    LIVEKIT_API_SECRET,
    STT_SAMPLE_RATE,
    TTS_SAMPLE_RATE,
    ECHO_COOLDOWN_S,
    MAX_RECORDING_S,
    get_setting,
)

AGENT_IDENTITY_PREFIX = "relay-agent"
LIVEKIT_SAMPLE_RATE = TTS_SAMPLE_RATE  # Publish at Kokoro's native rate to avoid resampling artifacts
# TTS publish slice: 100ms of 16-bit mono PCM (matches the old stream chunk size).
_TTS_SLICE_BYTES = (LIVEKIT_SAMPLE_RATE // 10) * BYTES_PER_SAMPLE
NUM_CHANNELS = 1

# VAD internals (not user-configurable)
# LiveKit delivers 10ms frames at 48kHz (480 samples).  WebRTC VAD natively
# supports 48kHz with 10ms frames, so we pass raw frames directly — no
# resampling needed for VAD.  Audio is only resampled to 16kHz (STT_SAMPLE_RATE)
# when building the WAV for Whisper transcription.
LIVEKIT_INPUT_RATE = 48000  # LiveKit always delivers 48kHz audio
VAD_FRAME_MS = 10  # WebRTC VAD frame size — matches LiveKit's 10ms frames

# Maximum audio buffer size in frames.  At 10ms/frame, 180s = 18000 frames.
# We add 10% headroom.  On overflow we TRANSCRIBE (not discard) audio.
_MAX_AUDIO_BUFFER_FRAMES = int(MAX_RECORDING_S / (VAD_FRAME_MS / 1000) * 1.1)

# Pre-roll buffer: keep the last N frames (~100ms at 10ms/frame) during
# non-speech periods so the onset of speech is preserved when VAD triggers.
_PREROLL_FRAMES = 10

# Speech onset debounce: require N consecutive VAD-positive frames before
# declaring speech onset.  Prevents background noise spikes from triggering
# speech detection and filling the buffer with noise.
_SPEECH_ONSET_FRAMES = 5  # ~50ms at 10ms/frame

# Whisper noise/hallucination filtering.
#
# When Whisper processes silence or ambient noise it frequently hallucinates
# bracketed/parenthesized artifacts like [music], (silence), ♪, etc.
# Instead of discarding the entire transcription, we STRIP these artifacts
# from the text. If nothing meaningful remains, we signal the web client
# to disable auto-listen (preventing a record→transcribe→filter loop).
#
# Only bracketed/parenthesized patterns are stripped — never plain text that
# could be real speech.
#
# Sources:
#   - https://arxiv.org/html/2501.11378v1 (AGH University hallucination study)
#   - https://github.com/openai/whisper/discussions/679
#   - https://github.com/openai/whisper/discussions/928

import re as _re

# Patterns to strip from transcriptions (case-insensitive).
# Only includes bracketed/parenthesized artifacts and music symbols.
NOISE_STRIP_PATTERNS = [
    # Bracketed markers: [anything] and (anything) that Whisper hallucinates
    r"\[blank[_ ]audio\]",
    r"\(blank audio\)",
    r"\[silence\]",
    r"\(silence\)",
    r"\(no audio\)",
    r"\[no audio\]",
    r"\[inaudible\]",
    r"\[music(?:\s+playing)?\]",
    r"\(music(?:\s+playing)?\)",
    r"\[applause\]",
    r"\(applause\)",
    r"\[laughter\]",
    r"\(laughter\)",
    r"\[typing\]",
    r"\[clapping\]",
    r"\[buzzing\]",
    r"\[noise\]",
    r"\(noise\)",
    r"\[door\s+(?:opens|closes)\]",
    r"\(door\s+(?:opens|closes)\)",
    r"\[footsteps\]",
    r"\(footsteps\)",
    r"\[coughing\]",
    r"\(coughing\)",
    r"\[sighing\]",
    r"\(sighing\)",
    r"\[breathing\]",
    r"\(breathing\)",
    r"\[static\]",
    r"\(static\)",
    r"\[wind\]",
    r"\(wind\)",
    r"\[birds?\s+chirping\]",
    r"\(birds?\s+chirping\)",
    r"\[phone\s+ringing\]",
    r"\(phone\s+ringing\)",
    r"\[bell\s+rings?\]",
    r"\(bell\s+rings?\)",
    r"\[chimes?\]",
    r"\(chimes?\)",
    # Generic bracketed/parenthesized content that looks like stage directions
    r"\[[\w\s]+(?:playing|music|noise|sound)\]",
    r"\([\w\s]+(?:playing|music|noise|sound)\)",
    # Generic: ANY bracketed or parenthesized content — Whisper uses these
    # exclusively for non-speech sounds (e.g. [BLANK_AUDIO], (keyboard clicking)).
    # Real speech is never wrapped in brackets or parentheses.
    r"\[[^\]]*\]",
    r"\([^)]*\)",
    # Music symbols
    r"[♪♫]+",
    # Attribution artifacts (always hallucinated, never real speech)
    r">>",
]

# Compiled regex: matches any noise pattern (case-insensitive)
_NOISE_RE = _re.compile(
    "|".join(NOISE_STRIP_PATTERNS),
    _re.IGNORECASE,
)


def strip_noise(text: str) -> str:
    """Strip known Whisper hallucination artifacts from text.

    Returns the cleaned text with artifacts removed and whitespace normalized.
    """
    cleaned = _NOISE_RE.sub("", text)
    # Collapse multiple spaces left by stripping
    cleaned = _re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned

# Voice commands: spoken phrases that trigger actions instead of being
# sent to Claude. Each entry has a regex, a match mode, and is dispatched
# by name in _dispatch_voice_command() on SessionRoom. Adding a new
# command means: (1) add an entry here, (2) handle the name in the
# dispatcher. Keep `exact` mode for short trigger phrases to minimize
# Whisper hallucination false-positives.
class _VoiceCommand:
    __slots__ = ("name", "pattern", "mode")

    def __init__(self, name: str, pattern: "_re.Pattern[str]", mode: str):
        # mode: "exact" → pattern.match against the whole utterance
        #       "contains" → pattern.search anywhere in the utterance
        self.name = name
        self.pattern = pattern
        self.mode = mode


_VOICE_COMMANDS: list[_VoiceCommand] = [
    _VoiceCommand(
        "disable_auto_listen",
        _re.compile(
            r"^\s*(?:"
            r"(?:disable|stop|turn off|kill)\s+(?:auto[- ]?listen(?:ing)?|recording|microphone|the mic(?:rophone)?)"
            r"|stop\s+listening"
            r")\s*\.?\s*$",
            _re.IGNORECASE,
        ),
        "exact",
    ),
    _VoiceCommand(
        "switch_to",
        # Captures everything after "switch to" up to terminal punctuation.
        # `contains` mode lets natural pre-amble work ("ok, switch to baby list").
        _re.compile(
            r"\bswitch(?:ing)?\s+to\s+(?P<target>[^.!?]+?)(?:[.!?]|$)",
            _re.IGNORECASE,
        ),
        "contains",
    ),
]


def match_voice_command(text: str) -> Optional[tuple[str, dict]]:
    """Check if text matches a voice command.

    Returns (command_name, capture_dict) or None. The capture dict
    contains any named groups from the matching regex (e.g. {"target": "..."}).
    """
    for cmd in _VOICE_COMMANDS:
        m = cmd.pattern.match(text) if cmd.mode == "exact" else cmd.pattern.search(text)
        if m:
            return cmd.name, m.groupdict()
    return None


# Error state auto-recovers to idle after this many seconds.
ERROR_RECOVERY_S = 5.0

# Brief debounce after entering idle to let mic settle before accepting speech.
IDLE_DEBOUNCE_S = 0.25


class SessionRoom:
    """Per-session LiveKit room with its own audio pipeline and state machine."""

    def __init__(self, session_id: str, room_name: str, registry, notify_status_fn, notify_transcript_fn, notify_client_event_fn=None, metadata_store=None, notify_client_audio_fn=None, deliver_text_fn=None):
        self.session_id = session_id
        self.room_name = room_name
        self.registry = registry
        self.notify_status_fn = notify_status_fn
        self.notify_transcript_fn = notify_transcript_fn
        # Push arbitrary {type: ..., ...} JSON to web clients connected to
        # this session. Used by voice commands like "switch to ..." to
        # ask the client to do something in-app.
        self.notify_client_event_fn = notify_client_event_fn
        # Binary TTS audio frames for clients that subscribed (speech_stream.py).
        self.notify_client_audio_fn = notify_client_audio_fn
        # Sends the user's transcribed words to Claude (server._deliver_text:
        # through the session's bridge, or the daemon for older sessions).
        self.deliver_text_fn = deliver_text_fn
        # User-facing renames live in metadata_store (display_name).
        # Registry.name is the folder-derived default. Voice fuzzy match
        # prefers display_name when present.
        self.metadata_store = metadata_store

        self.room: rtc.Optional[Room] = None
        self.audio_source: rtc.Optional[AudioSource] = None
        self._local_audio_track: Optional[rtc.LocalAudioTrack] = None
        self._running = False

        # Audio/VAD state
        # Use a pre-allocated ring buffer to reduce numpy allocation churn.
        # Each frame is ~960 bytes (480 samples * 2 bytes/sample at 48kHz/10ms).
        self._audio_buffer: list[np.ndarray] = []
        self._audio_buffer_sample_count: int = 0  # track total samples without len() calls
        self._preroll_buffer: collections.deque[np.ndarray] = collections.deque(maxlen=_PREROLL_FRAMES)
        # Reusable sample buffer for frame copies (avoids np.array() per frame)
        self._frame_copy_buf: Optional[np.ndarray] = None
        self._vad = None
        self._vad_aggressiveness: int = 0
        self._is_speaking = False
        self._waiting_for_response = False
        self._speaking_ended_at: float = 0.0
        # True from speech onset until the utterance is handed to Whisper.
        # Clients keep the mic open while it's set, whatever Claude is doing,
        # so a tool call mid-sentence can't cut the user off.
        self._user_speaking = False
        # Utterances being transcribed (kept referenced until they finish).
        self._utterance_tasks: set[asyncio.Task] = set()

        # Status state machine
        self._current_state: str = "idle"
        self._current_activity: Optional[str] = None
        self._error_timer: asyncio.Optional[Task] = None
        self._pending_listening: Optional[str] = None
        self._pending_listening_at: float = 0.0
        self._idle_entered_at: float = 0.0
        self._last_status_update_at: float = 0.0

        # Track audio stream tasks per participant
        self._audio_stream_tasks: dict[str, asyncio.Task] = {}

        # Queue to serialize TTS responses (prevents concurrent playback conflicts)
        # Items are (text, message_id); message_id links the speech_* events
        # to the streamed transcript entry (None for other TTS sources).
        self._response_queue: asyncio.Queue[tuple[str, Optional[str]]] = asyncio.Queue(maxsize=50)
        self._response_worker_task: asyncio.Optional[Task] = None

        # TTS cancellation (Phase 3): set when user interrupts or /cancel-tts called.
        # _play_tts_response checks this between PCM chunks and aborts if set.
        self._tts_cancel_event: asyncio.Event = asyncio.Event()

    async def start(self):
        """Connect to this session's LiveKit room."""
        self._running = True

        # Initialize VAD
        try:
            import webrtcvad
            self._vad_aggressiveness = get_setting("vad_aggressiveness")
            self._vad = webrtcvad.Vad(self._vad_aggressiveness)
        except ImportError:
            print(f"[room:{self.room_name}] ERROR: webrtcvad not installed — speech detection disabled")

        self.room = rtc.Room()

        # Set up event handlers
        self.room.on("track_subscribed")(self._on_track_subscribed)
        self.room.on("participant_connected")(self._on_participant_connected)
        self.room.on("participant_disconnected")(self._on_participant_disconnected)

        # Generate token for this specific room
        identity = f"{AGENT_IDENTITY_PREFIX}-{self.room_name}"
        token = (
            api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
            .with_identity(identity)
            .with_name(f"Agent ({self.room_name})")
            .with_grants(api.VideoGrants(room_join=True, room=self.room_name))
            .to_jwt()
        )

        try:
            await self.room.connect(
                LIVEKIT_URL,
                token,
                options=rtc.RoomOptions(auto_subscribe=True),
            )
            print(f"[room:{self.room_name}] Connected to LiveKit room")
        except Exception as e:
            print(f"[room:{self.room_name}] Failed to connect to LiveKit: {e}")
            self._running = False
            return

        # Create audio source for publishing TTS
        self.audio_source = rtc.AudioSource(LIVEKIT_SAMPLE_RATE, NUM_CHANNELS)
        self._local_audio_track = rtc.LocalAudioTrack.create_audio_track("agent-voice", self.audio_source)
        opts = rtc.TrackPublishOptions()
        opts.source = rtc.TrackSource.SOURCE_MICROPHONE
        await self.room.local_participant.publish_track(self._local_audio_track, opts)
        print(f"[room:{self.room_name}] Published audio track")

        # Start the response worker to serialize TTS playback
        self._response_worker_task = asyncio.create_task(self._response_worker())

    async def stop(self):
        """Disconnect from LiveKit room and clean up all resources."""
        self._running = False

        # Cancel response worker
        if self._response_worker_task and not self._response_worker_task.done():
            self._response_worker_task.cancel()
            try:
                await self._response_worker_task
            except (asyncio.CancelledError, Exception):
                pass
        self._response_worker_task = None

        # Cancel all audio stream tasks and wait for them to finish cleanup
        tasks_to_cancel = []
        for task in self._audio_stream_tasks.values():
            if not task.done():
                task.cancel()
                tasks_to_cancel.append(task)
        for task in tasks_to_cancel:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._audio_stream_tasks.clear()

        # Cancel timers
        if self._error_timer and not self._error_timer.done():
            self._error_timer.cancel()
        self._error_timer = None

        # Drain the response queue to release any held text references
        while not self._response_queue.empty():
            try:
                self._response_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

        # Clear audio buffer
        self._clear_audio_buffer()

        # Close native AudioSource BEFORE disconnecting room — releases internal
        # C++ frame queue and codec resources that Python GC cannot reclaim.
        if self.audio_source:
            try:
                self.audio_source.clear_queue()
                await self.audio_source.aclose()
            except Exception as e:
                print(f"[room:{self.room_name}] Error closing audio source: {e}")
            self.audio_source = None

        # Release the local track reference (unpublished automatically on disconnect)
        self._local_audio_track = None

        if self.room:
            # Unregister event handlers BEFORE disconnect to break circular
            # references (Room -> callback -> SessionRoom -> Room).  The
            # room.on() decorator stores strong refs to our bound methods.
            try:
                self.room.off("track_subscribed", self._on_track_subscribed)
            except Exception:
                pass
            try:
                self.room.off("participant_connected", self._on_participant_connected)
            except Exception:
                pass
            try:
                self.room.off("participant_disconnected", self._on_participant_disconnected)
            except Exception:
                pass

            try:
                await asyncio.wait_for(self.room.disconnect(), timeout=5.0)
            except asyncio.TimeoutError:
                print(f"[room:{self.room_name}] WARNING: room.disconnect() timed out after 5s, forcing cleanup")
            except Exception as e:
                print(f"[room:{self.room_name}] Error during disconnect: {e}")
            self.room = None

        # Release the VAD instance (holds native C resources)
        self._vad = None

        # Drop references to registry/callbacks to break reference cycles
        self.registry = None
        self.notify_status_fn = None
        self.notify_transcript_fn = None

        # Force a GC cycle to reclaim circular references involving native
        # LiveKit objects that prevent normal refcounting cleanup.
        gc.collect()

        print(f"[room:{self.room_name}] Disconnected")

    def _on_participant_connected(self, participant: rtc.RemoteParticipant):
        print(f"[room:{self.room_name}] Participant connected: {participant.identity}")

    def _on_participant_disconnected(self, participant: rtc.RemoteParticipant):
        print(f"[room:{self.room_name}] Participant disconnected: {participant.identity}")
        task = self._audio_stream_tasks.pop(participant.identity, None)
        if task and not task.done():
            task.cancel()

    def _on_track_subscribed(
        self,
        track: rtc.Track,
        publication: rtc.RemoteTrackPublication,
        participant: rtc.RemoteParticipant,
    ):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            # Schedule async handler so we can await the old task's cleanup
            # (including stream.aclose()) before creating a new stream.
            asyncio.ensure_future(self._replace_audio_stream(track, participant))

    async def _replace_audio_stream(
        self,
        track: rtc.Track,
        participant: rtc.RemoteParticipant,
    ):
        """Cancel the old audio stream task (if any), await its cleanup, then start a new one."""
        identity = participant.identity
        existing = self._audio_stream_tasks.pop(identity, None)
        if existing and not existing.done():
            print(f"[room:{self.room_name}] Cancelling stale audio stream for {identity}")
            existing.cancel()
            try:
                await existing  # wait for finally block (stream.aclose()) to complete
            except (asyncio.CancelledError, Exception):
                pass

        print(f"[room:{self.room_name}] Subscribed to audio from {identity}")
        audio_stream = rtc.AudioStream(track)
        task = asyncio.create_task(self._process_audio_stream(audio_stream, participant))
        self._audio_stream_tasks[identity] = task

    def _clear_audio_buffer(self):
        """Clear the audio buffer and pre-roll buffer, releasing memory."""
        self._audio_buffer.clear()
        self._audio_buffer_sample_count = 0
        self._preroll_buffer.clear()

    async def _process_audio_stream(
        self,
        stream: rtc.AudioStream,
        participant: rtc.RemoteParticipant,
    ):
        """Process incoming audio frames with VAD and transcription.

        LiveKit delivers 10ms frames at 48kHz (480 samples).  WebRTC VAD
        supports 48kHz natively, so we pass raw frames directly — no
        resampling in the hot loop.  Audio is resampled to 16kHz only when
        building the WAV for Whisper in _handle_utterance().
        """
        self._clear_audio_buffer()
        speech_detected = False
        consecutive_speech = 0
        silence_ms = 0
        speech_start_time = None
        _frame_logged = False
        frames = stream.__aiter__()

        try:
            while self._running:
                # Mid-utterance, a gap in frames (the client muted or dropped
                # its track) ends the utterance like silence does, so what was
                # said is transcribed rather than held until the mic returns.
                if speech_detected:
                    gap_s = max(get_setting("silence_threshold_ms") / 1000.0, 0.5) + 0.5
                    try:
                        event = await asyncio.wait_for(frames.__anext__(), timeout=gap_s)
                    except asyncio.TimeoutError:
                        print(f"[room:{self.room_name}] No audio for {gap_s:.1f}s mid-utterance, transcribing")
                        await self._finish_utterance(participant)
                        speech_detected = False
                        consecutive_speech = 0
                        silence_ms = 0
                        speech_start_time = None
                        continue
                    except StopAsyncIteration:
                        break
                else:
                    try:
                        event = await frames.__anext__()
                    except StopAsyncIteration:
                        break

                # These gates only keep a new utterance from starting; one the
                # user is already speaking always finishes.
                if not speech_detected:
                    if self._waiting_for_response:
                        continue
                    if time.time() - self._speaking_ended_at < ECHO_COOLDOWN_S:
                        continue
                    if time.time() - self._idle_entered_at < IDLE_DEBOUNCE_S:
                        continue

                frame = event.frame
                # Copy frame data into a compact numpy array.  Using
                # np.frombuffer + .copy() is faster than np.array() and
                # produces a contiguous buffer that can be freed cleanly.
                samples = np.frombuffer(frame.data, dtype=np.int16).copy()

                # TTS barge-in: if Claude is currently speaking and the user
                # begins to speak, cancel the TTS stream so the user is
                # heard.  VAD needs a few frames of speech before we trust
                # it — spurious RMS spikes from the TTS itself would cause
                # self-cancellation otherwise.
                if self._is_speaking and speech_detected:
                    # Claude started speaking over the user: the user wins.
                    await self.cancel_tts()
                elif self._is_speaking:
                    if self._detect_speech(samples, frame.sample_rate):
                        consecutive_speech += 1
                        if consecutive_speech >= _SPEECH_ONSET_FRAMES:
                            print(f"[room:{self.room_name}] Barge-in detected, cancelling TTS")
                            await self.cancel_tts()
                            consecutive_speech = 0
                    else:
                        consecutive_speech = 0
                    continue

                if not _frame_logged:
                    rms = np.sqrt(np.mean(samples.astype(np.float64) ** 2))
                    print(f"[room:{self.room_name}] Audio stream: {len(samples)} samples @ "
                          f"{frame.sample_rate}Hz ({len(samples)*1000/frame.sample_rate:.0f}ms) rms={rms:.0f}")
                    _frame_logged = True

                # VAD runs directly on raw 48kHz frames — no resampling needed
                is_speech = self._detect_speech(samples, frame.sample_rate)

                if is_speech:
                    if not speech_detected:
                        consecutive_speech += 1
                        self._preroll_buffer.append(samples)
                        if consecutive_speech < _SPEECH_ONSET_FRAMES:
                            continue
                        speech_detected = True
                        speech_start_time = time.time()
                        self._audio_buffer.extend(self._preroll_buffer)
                        self._preroll_buffer.clear()
                        print(f"[room:{self.room_name}] Speech detected from {participant.identity}")
                        await self._set_user_speaking(True)
                    else:
                        self._audio_buffer.append(samples)
                    silence_ms = 0
                elif speech_detected:
                    self._audio_buffer.append(samples)
                    silence_ms += VAD_FRAME_MS
                else:
                    consecutive_speech = 0
                    self._preroll_buffer.append(samples)
                    continue

                # Hard cap: transcribe accumulated audio instead of discarding
                if len(self._audio_buffer) > _MAX_AUDIO_BUFFER_FRAMES:
                    print(f"[room:{self.room_name}] Buffer overflow ({len(self._audio_buffer)} frames), "
                          f"force-transcribing")
                    await self._finish_utterance(participant)
                    speech_detected = False
                    consecutive_speech = 0
                    silence_ms = 0
                    speech_start_time = None
                    continue

                # Recreate VAD if aggressiveness setting changed
                if self._vad:
                    current_agg = get_setting("vad_aggressiveness")
                    if current_agg != self._vad_aggressiveness:
                        try:
                            import webrtcvad
                            self._vad_aggressiveness = current_agg
                            self._vad = webrtcvad.Vad(current_agg)
                            print(f"[room:{self.room_name}] VAD aggressiveness updated to {current_agg}")
                        except Exception as e:
                            print(f"[room:{self.room_name}] Failed to update VAD aggressiveness: {e}")

                if speech_detected and speech_start_time:
                    speech_duration = time.time() - speech_start_time
                    current_silence_threshold = get_setting("silence_threshold_ms")
                    current_min_speech = get_setting("min_speech_duration_s")
                    timed_out = speech_duration >= MAX_RECORDING_S
                    silence_ended = silence_ms >= current_silence_threshold and speech_duration >= current_min_speech

                    if timed_out or silence_ended:
                        reason = "timeout" if timed_out else "silence"
                        print(f"[room:{self.room_name}] End of speech ({speech_duration:.1f}s, {reason}), transcribing...")
                        await self._finish_utterance(participant)
                        speech_detected = False
                        consecutive_speech = 0
                        silence_ms = 0
                        speech_start_time = None
        finally:
            # The stream ended (track unpublished, participant left) mid-
            # utterance: transcribe what was captured instead of dropping it.
            if speech_detected and self._audio_buffer and self._running:
                print(f"[room:{self.room_name}] Audio stream ended mid-utterance, transcribing")
                try:
                    await asyncio.shield(self._finish_utterance(participant))
                except BaseException as e:
                    print(f"[room:{self.room_name}] Could not transcribe cut-off utterance: {e}")
            self._clear_audio_buffer()
            if self._user_speaking:
                try:
                    await self._set_user_speaking(False)
                except BaseException:
                    pass
            # Close the native AudioStream to release C++ decoder/buffer
            # resources.  Without this, each reconnecting participant leaks
            # the entire native audio pipeline (~MBs of codec state).
            try:
                await stream.aclose()
            except Exception as e:
                print(f"[room:{self.room_name}] Error closing audio stream: {e}")

    async def _finish_utterance(self, participant: rtc.RemoteParticipant):
        """Transcribe the buffered utterance, then give the floor back.

        Runs as its own task, shielded: the speaker disconnecting (which
        cancels the audio stream task) must not lose what they just said.
        """
        task = asyncio.create_task(self._transcribe_and_release(participant))
        self._utterance_tasks.add(task)
        task.add_done_callback(self._utterance_tasks.discard)
        await asyncio.shield(task)

    async def _transcribe_and_release(self, participant: rtc.RemoteParticipant):
        try:
            await self._handle_utterance(participant)
        except Exception as e:
            print(f"[room:{self.room_name}] Error handling utterance: {e}")
        finally:
            self._clear_audio_buffer()
            await self._set_user_speaking(False)

    async def _set_user_speaking(self, speaking: bool):
        """Tell clients whether the user holds the floor (see _user_speaking)."""
        if self._user_speaking == speaking:
            return
        self._user_speaking = speaking
        if self.notify_client_event_fn:
            try:
                await self.notify_client_event_fn(self.session_id, {
                    "type": "user_speaking",
                    "session_id": self.session_id,
                    "speaking": speaking,
                    "ts": time.time(),
                })
            except Exception:
                pass

    def _detect_speech(self, samples: np.ndarray, sample_rate: int) -> bool:
        """Detect speech using WebRTC VAD on raw audio frames.

        WebRTC VAD supports 8/16/32/48kHz with 10/20/30ms frames.  We pass
        raw 48kHz frames directly — VAD internally downsamples to 8kHz.
        No energy fallback; failures are logged explicitly.
        """
        if not self._vad:
            return False

        try:
            frame_samples = int(sample_rate * VAD_FRAME_MS / 1000)
            if len(samples) >= frame_samples:
                chunk = samples[:frame_samples]
                return self._vad.is_speech(chunk.tobytes(), sample_rate)
            else:
                print(f"[room:{self.room_name}] WARNING: frame too small for VAD "
                      f"({len(samples)} samples, need {frame_samples})")
                return False
        except Exception as e:
            print(f"[room:{self.room_name}] VAD error: {e}")
            return False

    async def _handle_utterance(self, participant: rtc.RemoteParticipant):
        """Transcribe buffered audio and forward to the connected Claude session."""
        if not self._audio_buffer:
            return

        all_audio = np.concatenate(self._audio_buffer)
        self._clear_audio_buffer()

        # Resample from 48kHz to 16kHz for Whisper, off the event loop.
        if LIVEKIT_INPUT_RATE != STT_SAMPLE_RATE:
            all_audio = await asyncio.to_thread(_resample, all_audio, LIVEKIT_INPUT_RATE, STT_SAMPLE_RATE)

        duration_s = len(all_audio) / STT_SAMPLE_RATE
        print(f"[room:{self.room_name}] Sending {duration_s:.1f}s of audio to Whisper")
        wav_bytes = _to_wav(all_audio, STT_SAMPLE_RATE)
        del all_audio

        session = await self.registry.get(self.session_id)

        if session:
            await self._notify_status("thinking", "Transcribing speech...")
        try:
            text = await audio_pipeline.transcribe(wav_bytes, "wav")
        except Exception as e:
            print(f"[room:{self.room_name}] Whisper STT error: {e}")
            if session:
                await self._notify_status("error", "Speech-to-text failed. Is Whisper running?")
                self._schedule_error_recovery()
            return

        # Strip known Whisper hallucination artifacts (bracketed/parenthesized noise)
        cleaned = strip_noise(text.strip())

        if cleaned != text.strip():
            print(f"[room:{self.room_name}] Stripped noise: {text.strip()!r} → {cleaned!r}")

        text = cleaned

        # If noise only or empty transcript, set idle mode but send signal to disable auto listen.
        if not text or len(text) < 2:
            print(f"[room:{self.room_name}] Noise-only transcription: {text.strip()!r}")
            if session:
                await self._notify_status("idle", disable_auto_listen=True)
            return

        # Check for voice commands before forwarding to Claude
        matched = match_voice_command(text)
        if matched:
            command, captures = matched
            print(f"[room:{self.room_name}] Voice command matched: {command} (from: {text!r}) captures={captures}")
            if command == "disable_auto_listen":
                await self._notify_status("idle", disable_auto_listen=True)
            elif command == "switch_to":
                await self._handle_switch_to(captures.get("target", ""))
            return

        # Apply inbound text-replacement rules (e.g. "by the way …" → "/btw …")
        # before the transcript broadcast so the UI shows what actually goes
        # to Claude.
        transformed = apply_inbound(text)
        if transformed != text:
            print(f"[room:{self.room_name}] Inbound rule fired: {text!r} → {transformed!r}")
            text = transformed

        print(f"[room:{self.room_name}] Transcribed: {text}")

        if not session:
            print(f"[room:{self.room_name}] No Claude session found")
            return

        # Send user transcript to web client
        if self.notify_transcript_fn:
            try:
                await self.notify_transcript_fn(self.session_id, "user", text)
            except Exception:
                pass

        # Forward the transcription to Claude (bridge plugin, or the
        # daemon's tmux paste for sessions without one).
        try:
            ok = bool(self.deliver_text_fn) and await self.deliver_text_fn(self.session_id, text, "voice")
            if ok:
                print(f"[room:{self.room_name}] Delivered text to session '{session.name}'")
                self._waiting_for_response = True
                await self._notify_status("thinking")
            else:
                print(f"[room:{self.room_name}] Text delivery failed; session may not be registered")
        except Exception as e:
            print(f"[room:{self.room_name}] Failed to deliver transcription: {e}")

    async def handle_claude_response(self, text: str, message_id: Optional[str] = None):
        """Queue a text response for serialized TTS playback."""
        item = (text, message_id)
        try:
            self._response_queue.put_nowait(item)
        except asyncio.QueueFull:
            print(f"[room:{self.room_name}] TTS response queue full, dropping oldest")
            try:
                self._response_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._response_queue.put_nowait(item)

    async def _handle_switch_to(self, raw_target: str):
        """Resolve a 'switch to <name>' voice command.

        Fuzzy-matches the captured text against the display names of all
        registered sessions and either pushes a switch request to the
        client + speaks confirmation, or speaks a "no match" miss.
        """
        import difflib

        target = (raw_target or "").strip().strip(",").strip()
        if not target:
            return

        sessions = await self.registry.list_sessions() if self.registry else []

        # Build a sid -> custom display_name map from metadata_store so user
        # renames (e.g. "KitchenSink" → "Compass") win over folder-derived
        # registry names.
        display_overrides: dict[str, str] = {}
        if self.metadata_store is not None:
            try:
                meta = await self.metadata_store.get_all()
                for row in meta or []:
                    dn = (row.get("display_name") or "").strip()
                    sid = row.get("session_id")
                    if dn and sid:
                        display_overrides[sid] = dn
            except Exception as e:
                print(f"[room:{self.room_name}] switch_to: metadata fetch failed: {e}")

        # Each candidate is (session_dict, primary_name, fallback_name).
        # Primary = user rename if any, else registry name. Fallback =
        # registry name when an override exists, so "babylist" still
        # matches a session renamed to something exotic.
        candidates = []
        for s in sessions:
            sid = s.get("session_id") or ""
            reg_name = s.get("name") or ""
            override = display_overrides.get(sid, "")
            primary = override or reg_name
            if not primary:
                continue
            fallback = reg_name if override else ""
            candidates.append((s, primary, fallback))
        if not candidates:
            await self.handle_claude_response("No sessions available to switch to.")
            return

        # Score each session's display name by fuzzy ratio. Token-style
        # normalization (lowercase, collapse whitespace) keeps "BabyList Web"
        # and "babylist web" comparable.
        def norm(s: str) -> str:
            return " ".join(s.lower().split())

        target_n = norm(target)

        def _score(target_n: str, name: str) -> float:
            if not name:
                return 0.0
            name_n = norm(name)
            r = difflib.SequenceMatcher(None, target_n, name_n).ratio()
            # Substring boost — Whisper often appends filler words ("switch
            # to compass please") so the captured target is longer than the
            # actual name. Bidirectional containment treats those as near-
            # perfect matches.
            if name_n in target_n or target_n in name_n:
                r = max(r, 0.9)
            return r

        scored = []
        for sess, primary, fallback in candidates:
            ratio = max(_score(target_n, primary), _score(target_n, fallback))
            scored.append((ratio, sess, primary))
        scored.sort(key=lambda t: t[0], reverse=True)

        best_ratio, best_sess, best_name = scored[0]
        runner_ratio = scored[1][0] if len(scored) > 1 else 0.0

        # Acceptance: best must clear 0.5 AND lead the runner-up by 0.1.
        # When there's only one session, the lead check is moot.
        clear_lead = (best_ratio - runner_ratio) >= 0.1 or len(scored) == 1
        if best_ratio < 0.5 or not clear_lead:
            print(f"[room:{self.room_name}] switch_to: no clear match for {target!r} (best={best_name!r} r={best_ratio:.2f}, runner={runner_ratio:.2f})")
            await self.handle_claude_response(f"No match for {target}.")
            return

        target_sid = best_sess.get("session_id")
        print(f"[room:{self.room_name}] switch_to: {target!r} → {best_name!r} (r={best_ratio:.2f}) sid={target_sid}")

        if self.notify_client_event_fn and target_sid:
            try:
                await self.notify_client_event_fn(self.session_id, {
                    "type": "request_session_switch",
                    "target_session_id": target_sid,
                    "target_name": best_name,
                })
            except Exception as e:
                print(f"[room:{self.room_name}] switch_to: notify_client_event_fn failed: {e}")

        await self.handle_claude_response(f"Switched to {best_name}.")

    async def _response_worker(self):
        """Process TTS responses one at a time to prevent state conflicts."""
        while self._running:
            try:
                text, message_id = await self._response_queue.get()
                # Clear any stale cancel signal from the previous response
                self._tts_cancel_event.clear()
                await self._play_tts_response(text, message_id)
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[room:{self.room_name}] Response worker error: {e}")

    async def cancel_tts(self):
        """Cancel any in-progress or queued TTS playback.

        Sets the cancel event that _play_tts_response checks between PCM
        chunks.  Also drains the response queue so pending responses are
        dropped rather than played after the cancel.
        """
        self._tts_cancel_event.set()
        drained = 0
        while not self._response_queue.empty():
            try:
                self._response_queue.get_nowait()
                drained += 1
            except asyncio.QueueEmpty:
                break
        if drained:
            print(f"[room:{self.room_name}] cancel_tts drained {drained} queued response(s)")

    async def _play_tts_response(self, text: str, message_id: Optional[str] = None):
        """Stream-synthesize and play a single TTS response."""
        # tts_sanitize handles markdown/code/path stripping; outbound rules
        # cover anything else (acronym expansion, replacements, etc.). Order
        # is sanitize-then-rules so future outbound rules see clean prose.
        # When sanitize_for_tts is eventually folded into OUTBOUND_RULES this
        # collapses to a single apply_outbound call.
        spoken_text = apply_outbound(sanitize_for_tts(text))
        if not spoken_text:
            print(f"[room:{self.room_name}] TTS skipped: sanitized text is empty")
            return
        print(f"[room:{self.room_name}] Streaming TTS response: {spoken_text[:50]}...")

        self._is_speaking = True
        tts_started_at = time.time()
        await self._notify_status("speaking")
        # Per-session voice override (keyed by the folder-hash session ID);
        # a single-row SQLite read, so it adds no noticeable latency.
        voice = None
        if self.metadata_store is not None:
            try:
                voice = await self.metadata_store.get_voice(self.session_id)
            except Exception as e:
                print(f"[room:{self.room_name}] voice override lookup failed: {e}")
        speech = SpeechEmitter(self.session_id, self.notify_client_event_fn, self.notify_client_audio_fn)
        await speech.start(spoken_text, message_id)
        cancelled = False
        try:
            total_samples = 0
            first_frame_at: Optional[float] = None
            got_audio = False

            try:
                async for pcm, words in audio_pipeline.synthesize_speech_stream(spoken_text, voice=voice):
                    if self._tts_cancel_event.is_set():
                        cancelled = True
                        break
                    await speech.chunk(pcm, await phonemizer.annotate(words))
                    # Publish in 100ms slices so a cancel lands quickly even
                    # when Kokoro hands back many seconds of audio at once.
                    for i in range(0, len(pcm), _TTS_SLICE_BYTES):
                        if self._tts_cancel_event.is_set():
                            cancelled = True
                            break
                        if not got_audio:
                            first_frame_at = time.time()
                        got_audio = True
                        total_samples += await self._publish_audio_chunk(pcm[i:i + _TTS_SLICE_BYTES])
                    if cancelled:
                        break
                if cancelled:
                    print(f"[room:{self.room_name}] TTS cancelled mid-stream")
                    # Tell clients now; the playback wait below still runs.
                    await speech.end(cancelled=True)
            except Exception as e:
                print(f"[room:{self.room_name}] Kokoro TTS stream error: {e}")
                if not got_audio:
                    await self._notify_status("error", "Text-to-speech failed. Is Kokoro running?")
                    self._schedule_error_recovery()
                    return

            if not got_audio or first_frame_at is None:
                print(f"[room:{self.room_name}] TTS stream returned no audio")
                await self._notify_status("error", "Text-to-speech returned no audio.")
                self._schedule_error_recovery()
                return

            # Wait for client to finish playing the audio.
            #
            # The earliest the client can finish is:
            #   first_frame_at + audio_duration + pipeline_latency
            #
            # Pipeline latency accounts for: LiveKit server buffering (~100ms),
            # WebRTC jitter buffer (~200ms), network transit, and device audio
            # output buffer (~200-500ms on mobile). 2s is conservative.
            WEBRTC_PIPELINE_LATENCY_S = 1.0
            audio_duration = total_samples / LIVEKIT_SAMPLE_RATE
            # Pad the wait only when nothing else is queued.  Between back-to-back
            # chunks we wait just the audio duration so playback does not overlap,
            # but skip the 1s settle pad that otherwise inserts a gap on every
            # chunk boundary.  The last chunk keeps the pad so the end-of-turn
            # idle timing (mic re-enable) stays accurate.
            pad = WEBRTC_PIPELINE_LATENCY_S if self._response_queue.empty() else 0.0
            playback_end = first_frame_at + audio_duration + pad
            remaining = playback_end - time.time()
            if remaining > 0:
                print(f"[room:{self.room_name}] Waiting {remaining:.1f}s for playback to finish "
                      f"(audio={audio_duration:.1f}s, pad={pad}s)")
                await asyncio.sleep(remaining)

        finally:
            await speech.end(cancelled=cancelled or self._tts_cancel_event.is_set())
            self._is_speaking = False
            self._speaking_ended_at = time.time()
            self._clear_audio_buffer()

            # If more responses are queued, stay in speaking/thinking — don't go idle.
            # Preserve _pending_listening so the last response can transition to idle.
            if not self._response_queue.empty():
                return

            if self._pending_listening:
                # Stop hook signalled end-of-turn.
                # The turn is genuinely done — transition to idle so the mic
                # re-enables, regardless of any earlier status update bumps
                # from relay_activity calls made during the turn.
                self._pending_listening = None
                self._waiting_for_response = False
                self._current_activity = None
                await self._notify_status("idle")
            elif self._last_status_update_at > tts_started_at:
                # Claude sent a status update during TTS — still working
                self._pending_listening = None
                await self._notify_status("thinking", self._current_activity)
            else:
                self._pending_listening = None
                await self._notify_status("thinking")

    async def handle_claude_listening(self):
        """Called when Claude's turn ends (Stop hook) — ready for next voice input."""
        if self._is_speaking or not self._response_queue.empty():
            # TTS is playing or responses are queued — defer the idle transition
            self._pending_listening = self.session_id
            self._pending_listening_at = time.time()
            return

        self._waiting_for_response = False
        self._current_activity = None
        await self._notify_status("idle")

    async def handle_turn_start(self):
        """Claude started a turn (the bridge saw it): Claude has the floor."""
        if self._current_state in ("thinking", "speaking"):
            return
        self._waiting_for_response = True
        await self._notify_status("thinking")

    async def handle_text_message(self):
        """Called when a text message is sent — set status to thinking."""
        self._waiting_for_response = True
        await self._notify_status("thinking", "Processing text message...")

    async def handle_status_update(self, activity: str, *, agent_id: str = "", agent_type: str = "", tool_use_id: str = "", tool_name: str = ""):
        """Called when Claude sends a status_update with current activity."""
        self._last_status_update_at = time.time()
        self._current_activity = activity
        await self._notify_status("thinking", activity=activity, agent_id=agent_id, agent_type=agent_type, tool_use_id=tool_use_id, tool_name=tool_name)

    def get_current_status(self) -> dict:
        return {"state": self._current_state, "activity": self._current_activity}

    async def _publish_audio_chunk(self, pcm_bytes: bytes) -> int:
        """Publish a PCM chunk to LiveKit. Returns the number of output samples published."""
        if not self.audio_source:
            return 0

        samples = np.frombuffer(pcm_bytes, dtype=np.int16)
        total_samples = len(samples)

        frame_size = LIVEKIT_SAMPLE_RATE // 100  # 10ms frames

        # Pre-allocate a reusable padding buffer to avoid per-iteration np.pad allocations
        pad_buf = None

        for i in range(0, total_samples, frame_size):
            chunk = samples[i:i + frame_size]
            if len(chunk) < frame_size:
                if pad_buf is None:
                    pad_buf = np.zeros(frame_size, dtype=np.int16)
                pad_buf[:len(chunk)] = chunk
                pad_buf[len(chunk):] = 0
                chunk = pad_buf

            frame = rtc.AudioFrame.create(LIVEKIT_SAMPLE_RATE, NUM_CHANNELS, frame_size)
            audio_data = np.frombuffer(frame.data, dtype=np.int16)
            np.copyto(audio_data, chunk)
            await self.audio_source.capture_frame(frame)

        return total_samples

    async def _notify_status(self, state: str, activity: Optional[str] = None, *, disable_auto_listen: bool = False, agent_id: str = "", agent_type: str = "", tool_use_id: str = "", tool_name: str = ""):
        """Notify connected client of agent status change."""
        self._current_state = state
        self._current_activity = activity
        if state == "idle":
            self._idle_entered_at = time.time()
        if self.notify_status_fn:
            await self.notify_status_fn(self.session_id, state, activity, disable_auto_listen=disable_auto_listen, agent_id=agent_id, agent_type=agent_type, tool_use_id=tool_use_id, tool_name=tool_name)

    def _schedule_error_recovery(self):
        """Schedule auto-recovery from error state to idle."""
        if self._error_timer and not self._error_timer.done():
            self._error_timer.cancel()
        self._error_timer = asyncio.create_task(self._recover_from_error())

    async def _recover_from_error(self):
        """Auto-recover from error state after a delay."""
        try:
            await asyncio.sleep(ERROR_RECOVERY_S)
            print(f"[room:{self.room_name}] Error recovery — transitioning to idle")
            self._waiting_for_response = False
            self._current_activity = None
            await self._notify_status("idle")
        except asyncio.CancelledError:
            pass


class RelayAgent:
    """Manages per-session LiveKit rooms."""

    def __init__(self, registry, broadcast_fn, notify_status_fn=None, notify_transcript_fn=None, notify_client_event_fn=None, metadata_store=None, notify_client_audio_fn=None, deliver_text_fn=None):
        self.registry = registry
        self.broadcast_fn = broadcast_fn
        self.notify_status_fn = notify_status_fn
        self.notify_transcript_fn = notify_transcript_fn
        self.notify_client_event_fn = notify_client_event_fn
        self.notify_client_audio_fn = notify_client_audio_fn
        self.metadata_store = metadata_store
        self.deliver_text_fn = deliver_text_fn
        self._rooms: dict[str, SessionRoom] = {}  # session_id → SessionRoom

    async def add_session(self, session_id: str, room_name: str):
        """Create and start a LiveKit room for a new Claude session."""
        if session_id in self._rooms:
            return  # already exists

        room = SessionRoom(
            session_id=session_id,
            room_name=room_name,
            registry=self.registry,
            notify_status_fn=self.notify_status_fn,
            notify_transcript_fn=self.notify_transcript_fn,
            notify_client_event_fn=self.notify_client_event_fn,
            metadata_store=self.metadata_store,
            notify_client_audio_fn=self.notify_client_audio_fn,
            deliver_text_fn=self.deliver_text_fn,
        )
        self._rooms[session_id] = room
        await room.start()
        print(f"[agent] Added session room: {room_name}")

    async def remove_session(self, session_id: str):
        """Stop and remove a session's LiveKit room."""
        room = self._rooms.pop(session_id, None)
        if room:
            await room.stop()
            print(f"[agent] Removed session room: {room.room_name}")

    def get_room(self, session_id: str) -> Optional[SessionRoom]:
        """Get the room for a session."""
        return self._rooms.get(session_id)

    async def handle_claude_response(self, session_id: str, text: str, message_id: Optional[str] = None):
        room = self._rooms.get(session_id)
        if room:
            await room.handle_claude_response(text, message_id)

    async def handle_claude_listening(self, session_id: str):
        room = self._rooms.get(session_id)
        if room:
            await room.handle_claude_listening()

    async def handle_turn_start(self, session_id: str):
        room = self._rooms.get(session_id)
        if room:
            await room.handle_turn_start()

    async def handle_text_message(self, session_id: str, text: str, caller: str):
        room = self._rooms.get(session_id)
        if room:
            await room.handle_text_message()
            print(f"[room:{room.room_name}] Text message from {caller}: {text[:50]}...")

    async def handle_status_update(self, session_id: str, activity: str, *, agent_id: str = "", agent_type: str = "", tool_use_id: str = "", tool_name: str = ""):
        room = self._rooms.get(session_id)
        if room:
            await room.handle_status_update(activity, agent_id=agent_id, agent_type=agent_type, tool_use_id=tool_use_id, tool_name=tool_name)

    def get_current_status(self, session_id: str) -> dict:
        room = self._rooms.get(session_id)
        if room:
            return room.get_current_status()
        return {"state": "idle", "activity": None}

    async def stop(self):
        """Stop all rooms."""
        for session_id in list(self._rooms.keys()):
            await self.remove_session(session_id)


def _resample(samples: np.ndarray, from_rate: int, to_rate: int) -> np.ndarray:
    """Polyphase resampling: linear time, where an FFT resample of an
    awkward length can take seconds."""
    from math import gcd
    from scipy import signal as scipy_signal
    g = gcd(from_rate, to_rate)
    out = scipy_signal.resample_poly(samples.astype(np.float64), to_rate // g, from_rate // g)
    return np.clip(out, -32768, 32767).astype(np.int16)


def _to_wav(samples: np.ndarray, sample_rate: int) -> bytes:
    """Convert numpy int16 samples to WAV bytes.

    Pre-allocates the output buffer to avoid intermediate copies.
    """
    num_samples = len(samples)
    data_size = num_samples * 2
    # Pre-allocate the exact output size: 44-byte WAV header + raw PCM data
    buf = bytearray(44 + data_size)

    # WAV header (44 bytes)
    struct.pack_into("<4sI4s", buf, 0, b"RIFF", 36 + data_size, b"WAVE")
    struct.pack_into("<4sIHHIIHH", buf, 12,
                     b"fmt ", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16)
    struct.pack_into("<4sI", buf, 36, b"data", data_size)

    # Copy PCM data directly into the buffer
    raw = samples.tobytes()
    buf[44:] = raw
    del raw  # Release the temporary bytes object

    return bytes(buf)
