"""Hook into a stock Linux Voice Assistant (LVA) process for one camera.

LVA has no extension point for any of this, so the hook wraps four methods of
`linux_voice_assistant.satellite.VoiceSatelliteProtocol`:

* `wakeup`: instead of waking at once, report the detection to the
  arbitration service and wake only if it says this camera won.
* `handle_audio`: measure speech energy, and keep the audio heard while a
  decision is pending so the start of the command is not lost.
* `_emit`: report listening / thinking / speaking / idle, so other cameras
  stay quiet while this one is in a conversation; log what is played.
* `handle_voice_event`: notice pipeline progress, for the watchdog that
  resets an assistant stuck in "listening".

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
from typing import Any, Callable, Deque, Dict, Mapping, Optional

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

# Audio kept while a decision is pending: about two seconds of 64 ms blocks.
_PREROLL_CHUNKS = 32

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
    seq: int
    satellite: Any
    wake_word: Any
    preroll: Deque[bytes] = field(default_factory=lambda: deque(maxlen=_PREROLL_CHUNKS))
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
    ) -> None:
        self.settings = settings
        self._clock = clock
        self._timer_factory = timer_factory
        # False in tests: no service connection or watchdog thread is started.
        self._background = background
        self._link = link
        self._module: Any = None
        self._originals: Dict[str, Callable[..., Any]] = {}
        self._energy = EnergyWindow(settings.energy_window_ms)
        # Guards the pending table and keeps pre-roll ahead of live audio.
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
                deferred = hook._gate(satellite, wake_word)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Camera hook failed while handling a wake word; waking as stock LVA.")
                deferred = False
            if not deferred:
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
            f"replies play on {self.settings.out_sink or 'the default output'}.",
            flush=True,
        )
        return True

    # ------------------------------------------------------------------
    # Wake word
    # ------------------------------------------------------------------

    def _gate(self, satellite: Any, wake_word: Any) -> bool:
        """Ask the arbitration service about a detection. True if the wake-up is now in its hands."""
        if self._link is None:
            return False

        state = getattr(satellite, "state", None)
        if getattr(state, "muted", False) or getattr(satellite, "_pipeline_active", False):
            # Stock LVA ignores these itself; nothing to arbitrate.
            return False

        probabilities = getattr(wake_word, "_probabilities", None)
        confidence = statistics.fmean(probabilities) if probabilities else None
        cutoff = getattr(wake_word, "probability_cutoff", None) if confidence is not None else None

        with self._lock:
            self._seq += 1
            pending = _Pending(seq=self._seq, satellite=satellite, wake_word=wake_word)
            self._pending[pending.seq] = pending
            level = self._energy.level_dbfs()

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
        if not sent:
            with self._lock:
                self._pending.pop(pending.seq, None)
            return False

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

        # Holding the lock keeps live audio behind the pre-roll.
        with self._lock:
            self._originals["wakeup"](satellite, pending.wake_word)
            audio_message = getattr(self._module, "VoiceAssistantAudio", None)
            if pending.preroll and audio_message is not None and getattr(satellite, "_is_streaming_audio", False):
                satellite.send_messages([audio_message(data=chunk) for chunk in pending.preroll])

    # ------------------------------------------------------------------
    # Audio
    # ------------------------------------------------------------------

    def _on_audio(self, audio_chunk: bytes) -> None:
        self._energy.add(audio_chunk)
        for pending in self._pending.values():
            pending.preroll.append(audio_chunk)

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
