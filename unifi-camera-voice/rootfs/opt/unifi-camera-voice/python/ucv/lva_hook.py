"""Hook into a stock Linux Voice Assistant (LVA) process for one camera.

LVA has no extension point for any of this, so the hook wraps four methods of
`linux_voice_assistant.satellite.VoiceSatelliteProtocol`:

* `wakeup`: instead of waking at once, report the detection to the
  arbitration service and wake only if it says this camera won.
* `handle_audio`: measure speech energy, and keep a short rolling buffer of
  audio. A wake-word detector fires a little after the wake word has ended,
  and the decision takes a little longer; without the buffer, whatever was
  said in that gap (usually the first word of the command) is never sent.
* `_emit`: report listening / thinking / speaking / idle, so other cameras
  stay quiet while this one is in a conversation; log what is played.
* `handle_voice_event`: notice pipeline progress, for the watchdog that
  resets an assistant stuck in "listening".

It also wraps the `play` method of LVA's two player classes, so that an
announcement made of several files plays reliably (see `ucv/media.py`).

Two rules shape every line here:

1. Fail open. If the hook cannot be installed, the service cannot be reached
   or it does not answer in time, the assistant behaves exactly like stock
   LVA. Arbitration may degrade; the assistant must never go deaf.
2. Never break LVA. Every wrapper falls back to the original method if the
   hook's own code raises.

The hook is armed from `sitecustomize.py` and installs itself when LVA imports
its satellite module.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import json
import logging
import os
import socket
import statistics
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional

from . import media
from .scoring import EnergyWindow

TARGET_MODULE = "linux_voice_assistant.satellite"
REQUIRED_METHODS = ("wakeup", "handle_audio", "_emit", "handle_voice_event", "_tts_finished", "send_messages")

# LVA peripheral events that mean a change of conversation state.
_EVENT_STATES = {
    "wake_word_detected": "listening",
    "listening": "listening",
    "thinking": "thinking",
    "tts_speaking": "speaking",
    "idle": "idle",
    "disconnected": "idle",
}
_PLAYBACK = {
    "wake_word_detected": "wake chime",
    "tts_speaking": "spoken reply",
    "timer_ringing": "timer alarm",
}

# 16 kHz, 16-bit, mono: the only format LVA streams.
_BYTES_PER_MS = 32
# How much recent audio is kept so some of it can be sent ahead of the stream.
_ROLLING_MS = 1500
# Audio kept while a decision is pending: about two seconds of 64 ms blocks.
_PENDING_CHUNKS = 32

_LOGGER = logging.getLogger("ucv.hook")


@dataclass(frozen=True)
class HookSettings:
    camera_id: str
    camera_name: str = ""
    out_sink: str = ""
    arbiter_socket: Optional[str] = None
    energy_window_ms: int = 1000
    decision_timeout_s: float = 0.75
    listening_timeout_s: float = 0.0
    # The most audio from before the detection that may be sent ahead of the
    # stream; 0 = none. What is actually sent starts at the wake word's end.
    preroll_ms: int = 0

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> "HookSettings":
        def number(key: str, default: float) -> float:
            try:
                return float(environ.get(key, ""))
            except ValueError:
                return default

        return cls(
            camera_id=environ.get("UCV_CAMERA_ID", ""),
            camera_name=environ.get("UCV_CAMERA_NAME", ""),
            out_sink=environ.get("UCV_OUT_SINK", ""),
            arbiter_socket=environ.get("UCV_ARBITER_SOCKET") or None,
            energy_window_ms=max(1, int(number("UCV_ENERGY_WINDOW_MS", 1000))),
            decision_timeout_s=number("UCV_DECISION_TIMEOUT_MS", 750) / 1000.0,
            listening_timeout_s=number("UCV_LISTENING_TIMEOUT_S", 0),
            preroll_ms=max(0, min(_ROLLING_MS, int(number("UCV_PREROLL_MS", 0)))),
        )

    @property
    def label(self) -> str:
        return f"{self.camera_id} ({self.camera_name})" if self.camera_name else self.camera_id


class ArbiterLink:
    """A line-based connection to the arbitration service that reconnects by itself."""

    RETRY_SECONDS = 2.0

    def __init__(self, path: str, camera_id: str, on_decision: Callable[[Dict[str, Any]], None], on_disconnect: Callable[[], None]) -> None:
        self._path = path
        self._camera_id = camera_id
        self._on_decision = on_decision
        self._on_disconnect = on_disconnect
        self._socket: Optional[socket.socket] = None
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._run, name="ucv-arbiter-link", daemon=True).start()

    @property
    def connected(self) -> bool:
        return self._socket is not None

    def send(self, message: Mapping[str, Any]) -> bool:
        data = (json.dumps(message) + "\n").encode("utf-8")
        with self._lock:
            if self._socket is None:
                return False
            try:
                self._socket.sendall(data)
                return True
            except OSError:
                return False

    def _run(self) -> None:
        announced_failure = False
        while True:
            try:
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                connection.connect(self._path)
            except OSError:
                if not announced_failure:
                    _LOGGER.warning("Arbitration service is not reachable; answering wake words without arbitration until it is.")
                    announced_failure = True
                time.sleep(self.RETRY_SECONDS)
                continue

            announced_failure = False
            with self._lock:
                self._socket = connection
            self.send({"type": "hello", "camera": self._camera_id})
            _LOGGER.info("Connected to the arbitration service.")

            try:
                with connection.makefile("r", encoding="utf-8") as lines:
                    for line in lines:
                        try:
                            message = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(message, dict) and message.get("type") == "decision":
                            self._on_decision(message)
            except OSError:
                pass
            finally:
                with self._lock:
                    self._socket = None
                try:
                    connection.close()
                except OSError:
                    pass

            _LOGGER.warning("Lost the arbitration service; answering wake words without arbitration until it returns.")
            self._on_disconnect()
            time.sleep(self.RETRY_SECONDS)


@dataclass
class _Pending:
    """A wake-word detection that has not woken the assistant yet."""

    seq: int
    satellite: Any
    wake_word: Any
    detected_at: float
    # Audio from just before the detection, oldest first.
    before: List[bytes] = field(default_factory=list)
    # Audio that arrived between the detection and the wake-up.
    after: Deque[bytes] = field(default_factory=lambda: deque(maxlen=_PENDING_CHUNKS))
    timer: Optional[Any] = None


class Hook:
    """All hook behaviour, written against duck-typed objects so it can be tested without LVA."""

    def __init__(
        self,
        settings: HookSettings,
        link: Optional[Any] = None,
        clock: Callable[[], float] = time.monotonic,
        timer_factory: Callable[..., Any] = threading.Timer,
        background: bool = True,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self._clock = clock
        self._wall_clock = wall_clock
        self._timer_factory = timer_factory
        # False in tests: no service connection or watchdog thread is started.
        self._background = background
        self._link = link
        self._module: Any = None
        self._originals: Dict[str, Callable[..., Any]] = {}
        self._energy = EnergyWindow(settings.energy_window_ms)
        self._recent: Deque[bytes] = deque()
        self._recent_bytes = 0
        # Guards the audio buffers and keeps earlier audio ahead of live audio.
        self._lock = threading.RLock()
        self._pending: Dict[int, _Pending] = {}
        self._seq = 0
        self._listening_satellite: Any = None
        self._last_progress = 0.0

    # ------------------------------------------------------------------
    # Installation
    # ------------------------------------------------------------------

    def install(self, module: Any) -> bool:
        """Wrap LVA's satellite class. Returns False, changing nothing, if LVA does not look as expected."""
        protocol = getattr(module, "VoiceSatelliteProtocol", None)
        missing = [name for name in REQUIRED_METHODS if not callable(getattr(protocol, name, None))]
        if protocol is None or missing:
            _LOGGER.warning(
                "This Linux Voice Assistant version is not supported by the camera hook (missing: %s). Running without arbitration and without the listening watchdog.",
                ", ".join(missing) or "VoiceSatelliteProtocol",
            )
            return False

        self._module = module
        self._originals = {name: getattr(protocol, name) for name in ("wakeup", "handle_audio", "_emit", "handle_voice_event")}
        hook = self

        def wakeup(satellite: Any, wake_word: Any) -> None:
            try:
                handled = hook._on_wake_word(satellite, wake_word)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Camera hook failed while handling a wake word; waking as stock LVA.")
                handled = False
            if not handled:
                # Harmless if the hook had already woken it: LVA ignores a wake
                # word while its pipeline is active.
                hook._originals["wakeup"](satellite, wake_word)

        def handle_audio(satellite: Any, audio_chunk: bytes, audio_chunk_2: Optional[bytes] = None) -> None:
            with hook._lock:
                try:
                    hook._on_audio(audio_chunk)
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Camera hook failed while measuring audio.")
                hook._originals["handle_audio"](satellite, audio_chunk, audio_chunk_2)

        def _emit(satellite: Any, event: Any, data: Optional[Dict[str, Any]] = None) -> None:
            hook._originals["_emit"](satellite, event, data)
            try:
                hook._on_event(satellite, event, data)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Camera hook failed while reporting a state change.")

        def handle_voice_event(satellite: Any, event_type: Any, data: Dict[str, str]) -> Any:
            hook._last_progress = hook._clock()
            return hook._originals["handle_voice_event"](satellite, event_type, data)

        protocol.wakeup = wakeup
        protocol.handle_audio = handle_audio
        protocol._emit = _emit  # pylint: disable=protected-access
        protocol.handle_voice_event = handle_voice_event

        if self._background:
            if self.settings.arbiter_socket and self._link is None:
                self._link = ArbiterLink(self.settings.arbiter_socket, self.settings.camera_id, self.on_decision, self.on_link_lost)
                self._link.start()
            if self.settings.listening_timeout_s > 0:
                threading.Thread(target=self._watchdog_loop, name="ucv-watchdog", daemon=True).start()

        # Printed, not logged: this runs while LVA is still importing, before it
        # has configured logging, so an INFO record would be dropped.
        print(
            f"Camera hook active for {self.settings.label}: "
            f"arbitration {'on' if self.settings.arbiter_socket or self._link is not None else 'off'}, "
            f"listening watchdog {f'{self.settings.listening_timeout_s:g} s' if self.settings.listening_timeout_s > 0 else 'off'}, "
            f"pre-roll {self.settings.preroll_ms} ms, "
            f"replies play on {self.settings.out_sink or 'the default output'}.",
            flush=True,
        )
        if self._install_media():
            print(f"Announcement files for {self.settings.label} are fetched ahead of playback.", flush=True)
        return True

    def _install_media(self) -> bool:
        """Wrap LVA's players so multi-file announcements play reliably (see ucv/media.py)."""
        try:
            media_player = importlib.import_module("linux_voice_assistant.mpv_player").MpvMediaPlayer
            lib_player = importlib.import_module("linux_voice_assistant.player.libmpv").LibMpvPlayer
            return media.install(media_player, lib_player, self.settings.label) is not None
        except Exception:  # pylint: disable=broad-except
            # A different LVA layout: announcements keep stock behaviour.
            return False

    # ------------------------------------------------------------------
    # Wake word
    # ------------------------------------------------------------------

    def _on_wake_word(self, satellite: Any, wake_word: Any) -> bool:
        """Handle a detection. True if the hook has taken over waking the assistant."""
        state = getattr(satellite, "state", None)
        if getattr(state, "muted", False) or getattr(satellite, "_pipeline_active", False):
            # Stock LVA ignores these itself; nothing to arbitrate or to send.
            return False

        with self._lock:
            self._seq += 1
            pending = _Pending(
                seq=self._seq,
                satellite=satellite,
                wake_word=wake_word,
                detected_at=self._wall_clock(),
                # From the end of the wake word, never earlier: its tail would be
                # taken for the start of the command and end the request early.
                before=self._recent_audio(min(self.settings.preroll_ms, int(round(_detector_lag_s(wake_word) * 1000)))),
            )
            level = self._energy.level_dbfs()

        if self._link is None:
            self._wake(pending)
            return True

        probabilities = getattr(wake_word, "_probabilities", None)
        confidence = statistics.fmean(probabilities) if probabilities else None
        cutoff = getattr(wake_word, "probability_cutoff", None) if confidence is not None else None

        with self._lock:
            self._pending[pending.seq] = pending
        try:
            sent = self._link.send(
                {
                    "type": "detection",
                    "camera": self.settings.camera_id,
                    "seq": pending.seq,
                    "phrase": str(getattr(wake_word, "wake_word", "")),
                    "rms_dbfs": round(level, 2),
                    "confidence": confidence,
                    "cutoff": cutoff,
                }
            )
        except Exception:
            with self._lock:
                self._pending.pop(pending.seq, None)
            raise

        if not sent:
            # No arbitration service: wake as stock LVA, still with the earlier audio.
            with self._lock:
                self._pending.pop(pending.seq, None)
            self._wake(pending)
            return True

        pending.timer = self._timer_factory(self.settings.decision_timeout_s, self._on_timeout, [pending.seq])
        pending.timer.daemon = True
        pending.timer.start()
        return True

    def on_decision(self, message: Mapping[str, Any]) -> None:
        """The arbitration service answered one of our detections."""
        with self._lock:
            pending = self._pending.pop(message.get("seq"), None)  # type: ignore[arg-type]
        if pending is None:
            return
        if pending.timer is not None:
            pending.timer.cancel()

        if message.get("grant"):
            self._wake(pending)
        else:
            _LOGGER.info("Wake word ignored on %s: %s%s.", self.settings.label, message.get("reason", "denied"), f", {message['winner']} answers" if message.get("winner") else "")

    def on_link_lost(self) -> None:
        """The service went away: anything still waiting wakes as stock LVA would have."""
        with self._lock:
            waiting = list(self._pending.values())
            self._pending.clear()
        for pending in waiting:
            if pending.timer is not None:
                pending.timer.cancel()
            self._wake(pending)

    def _on_timeout(self, seq: int) -> None:
        with self._lock:
            pending = self._pending.pop(seq, None)
        if pending is None:
            return
        _LOGGER.warning("No decision from the arbitration service within %.0f ms; waking without arbitration.", self.settings.decision_timeout_s * 1000)
        self._wake(pending)

    def _wake(self, pending: _Pending) -> None:
        satellite = pending.satellite
        state = getattr(satellite, "state", None)
        if getattr(state, "satellite", satellite) is not satellite:
            # Home Assistant reconnected while we waited; that session is gone.
            return

        # Holding the lock keeps live audio behind the earlier audio.
        with self._lock:
            was_streaming = bool(getattr(satellite, "_is_streaming_audio", False))
            self._originals["wakeup"](satellite, pending.wake_word)
            if was_streaming or not getattr(satellite, "_is_streaming_audio", False):
                # LVA did not open a stream (or one was already open): nothing to prepend.
                return

            started_at = self._wall_clock()
            earlier = pending.before + list(pending.after)
            audio_message = getattr(self._module, "VoiceAssistantAudio", None)
            if earlier and audio_message is not None:
                satellite.send_messages([audio_message(data=chunk) for chunk in earlier])
            else:
                earlier = []

        before_ms = sum(len(chunk) for chunk in pending.before) // _BYTES_PER_MS if earlier else 0
        after_ms = sum(len(chunk) for chunk in pending.after) // _BYTES_PER_MS if earlier else 0
        lag_ms = int(round(_detector_lag_s(pending.wake_word) * 1000))
        if lag_ms:
            ended = f"wake word ended about {_clock_time(pending.detected_at - lag_ms / 1000)}, "
            starts = f"pre-roll starts {lag_ms - before_ms} ms after wake word end"
        else:
            ended = ""
            starts = "pre-roll starts at the detection (this wake word engine does not report its timing)"
        _LOGGER.info(
            "Run on %s: %sdetected %s, stream started %s, %s, sent %d ms of earlier audio first (%d ms from before the detection, %d ms while deciding).",
            self.settings.label,
            ended,
            _clock_time(pending.detected_at),
            _clock_time(started_at),
            starts,
            before_ms + after_ms,
            before_ms,
            after_ms,
        )

    # ------------------------------------------------------------------
    # Audio
    # ------------------------------------------------------------------

    def _on_audio(self, audio_chunk: bytes) -> None:
        self._energy.add(audio_chunk)

        self._recent.append(audio_chunk)
        self._recent_bytes += len(audio_chunk)
        limit = _ROLLING_MS * _BYTES_PER_MS
        while len(self._recent) > 1 and (self._recent_bytes - len(self._recent[0])) >= limit:
            self._recent_bytes -= len(self._recent.popleft())

        for pending in self._pending.values():
            pending.after.append(audio_chunk)

    def _recent_audio(self, milliseconds: int) -> List[bytes]:
        """Exactly the most recent stretch of audio of this length (or all there is), oldest first."""
        wanted = milliseconds * _BYTES_PER_MS
        if wanted <= 0:
            return []

        chunks: List[bytes] = []
        size = 0
        for chunk in reversed(self._recent):
            if size + len(chunk) > wanted:
                # Keep only the newest part of this chunk, on a sample boundary.
                keep = (wanted - size) & ~1
                if keep > 0:
                    chunks.append(chunk[len(chunk) - keep :])
                break
            chunks.append(chunk)
            size += len(chunk)
        chunks.reverse()
        return chunks

    # ------------------------------------------------------------------
    # State, playback log and watchdog
    # ------------------------------------------------------------------

    def _on_event(self, satellite: Any, event: Any, data: Optional[Mapping[str, Any]]) -> None:
        name = str(getattr(event, "value", event))

        playback = _PLAYBACK.get(name)
        if playback is not None:
            _LOGGER.info("Playback on %s: %s -> %s", self.settings.label, playback, self.settings.out_sink or "default output")

        state = _EVENT_STATES.get(name)
        if name == "muted" and data and data.get("muted"):
            state = "idle"
        if state is None:
            return

        if state == "listening":
            self._listening_satellite = satellite
            self._last_progress = self._clock()
        else:
            self._listening_satellite = None

        if self._link is not None:
            self._link.send({"type": "state", "camera": self.settings.camera_id, "state": state})

    def check_watchdog(self) -> bool:
        """Reset the pipeline if it has been listening too long without progress. True if it did."""
        timeout = self.settings.listening_timeout_s
        satellite = self._listening_satellite
        if timeout <= 0 or satellite is None:
            return False

        waited = self._clock() - self._last_progress
        if waited <= timeout:
            return False

        _LOGGER.warning("%s has been listening for %.0f s with no progress from Home Assistant; resetting it.", self.settings.label, waited)
        self._listening_satellite = None
        self.reset(satellite)
        return True

    def reset(self, satellite: Any) -> None:
        """Abandon the current pipeline run and return the assistant to idle."""
        satellite._is_streaming_audio = False  # pylint: disable=protected-access
        satellite._continue_conversation = False  # pylint: disable=protected-access

        request = getattr(self._module, "VoiceAssistantRequest", None)
        if request is not None:
            # Tells Home Assistant to drop the run, so a late reply is not spoken.
            satellite.send_messages([request(start=False)])

        # LVA's own end-of-run clean-up: clears the active flag, restores music
        # volume and announces idle (which also frees the other cameras).
        satellite._tts_finished()  # pylint: disable=protected-access

    def _watchdog_loop(self) -> None:
        while True:
            time.sleep(1.0)
            try:
                self.check_watchdog()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Camera hook failed while resetting a stuck pipeline.")


def _detector_lag_s(wake_word: Any) -> float:
    """How long the detector needs after the wake word before it can fire, at least.

    microWakeWord averages its last few outputs, so it cannot fire until that
    window has filled. Returns 0 when the model does not expose its timing.
    """
    window = getattr(wake_word, "sliding_window_size", None)
    stride = getattr(wake_word, "stride", None)
    if isinstance(window, int) and isinstance(stride, int) and window > 0 and stride > 0:
        return window * stride * 0.010  # one feature frame every 10 ms
    return 0.0


def _clock_time(timestamp: float) -> str:
    local = time.localtime(timestamp)
    return f"{time.strftime('%H:%M:%S', local)}.{int((timestamp % 1) * 1000):03d}"


# ----------------------------------------------------------------------------
# Arming: install when LVA imports its satellite module
# ----------------------------------------------------------------------------


class _InstallOnImport(importlib.abc.MetaPathFinder):
    def __init__(self, hook: Hook) -> None:
        self._hook = hook

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
        if fullname != TARGET_MODULE:
            return None

        # Step aside so the real finders resolve the module.
        sys.meta_path.remove(self)
        spec = importlib.util.find_spec(fullname)
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec

        execute = spec.loader.exec_module
        hook = self._hook

        def exec_module(module: Any) -> None:
            execute(module)
            try:
                hook.install(module)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Camera hook could not be installed; running as stock Linux Voice Assistant.")

        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


_armed: Optional[Hook] = None


def arm(environ: Optional[Mapping[str, str]] = None) -> Optional[Hook]:
    """Prepare to hook LVA in this process. Does nothing unless a camera id is configured."""
    global _armed  # pylint: disable=global-statement

    settings = HookSettings.from_env(os.environ if environ is None else environ)
    if not settings.camera_id:
        return None

    hook = Hook(settings)
    sys.meta_path.insert(0, _InstallOnImport(hook))
    _armed = hook
    return hook


def armed() -> Optional[Hook]:
    """The hook armed in this process, if any."""
    return _armed
