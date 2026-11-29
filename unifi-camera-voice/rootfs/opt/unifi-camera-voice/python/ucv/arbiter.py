"""The arbitration service: one process that decides which camera answers.

Every Linux Voice Assistant process connects to a Unix socket and reports its
wake-word detections and pipeline states as lines of JSON. This service feeds
them to the decision core in `ucv.arbitration`, sends each detection its
answer, and logs every decision so the window and the per-camera offsets can
be tuned from the add-on log.

Usage: python3 -m ucv.arbiter RUNTIME_CONFIG_JSON SOCKET_PATH
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .arbitration import (
    REASON_BUSY,
    REASON_DUPLICATE,
    REASON_SUPERSEDED,
    REASON_UNCONFIGURED,
    Arbiter,
    CameraConfig,
    Decision,
    Detection,
    Settings,
)
from .scoring import normalised_confidence


def build_arbiter(runtime: Mapping[str, Any]) -> Arbiter:
    """Create the decision core from the add-on's runtime configuration."""
    options = runtime["arbitration"]
    cameras = [CameraConfig(id=camera["id"], group=camera["group"], gain_offset_db=float(camera["gain_offset_db"])) for camera in runtime["cameras"]]
    settings = Settings(
        window_s=options["window_ms"] / 1000.0,
        tie_margin_db=float(options["tie_margin_db"]),
        confidence_weight_db=float(options["confidence_weight_db"]),
        echo_tail_s=options["echo_tail_ms"] / 1000.0,
        presence_hold_s=float(options["presence_hold_s"]),
    )
    return Arbiter(cameras, settings)


class ArbiterService:
    """Connects sockets to the decision core. All methods run on one event loop."""

    def __init__(
        self,
        arbiter: Arbiter,
        names: Mapping[str, str],
        offsets: Optional[Mapping[str, float]] = None,
        log: Callable[[str], None] = print,
        log_decisions: bool = True,
    ) -> None:
        self._arbiter = arbiter
        self._names = dict(names)
        self._offsets = dict(offsets or {})
        self._log = log
        self._log_decisions = log_decisions
        self._writers: Dict[str, asyncio.StreamWriter] = {}
        self._details: Dict[Tuple[str, int], Detection] = {}
        self._timer: Optional[asyncio.TimerHandle] = None
        self._last_decision_at: Optional[float] = None

    # ------------------------------------------------------------------
    # Connections
    # ------------------------------------------------------------------

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        camera: Optional[str] = None
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    camera = self.handle_message(message, writer, camera)
        except (ConnectionError, OSError):
            pass
        finally:
            if camera is not None and self._writers.get(camera) is writer:
                del self._writers[camera]
                self._log(f"{self._label(camera)} disconnected")
                self._dispatch(self._arbiter.disconnect(camera, self._now()))
                self._reschedule()
            writer.close()

    def handle_message(self, message: Mapping[str, Any], writer: Optional[asyncio.StreamWriter], camera: Optional[str]) -> Optional[str]:
        """Process one message. Returns the camera this connection speaks for."""
        now = self._now()
        kind = message.get("type")

        if kind == "hello":
            camera = str(message.get("camera", ""))
            if writer is not None:
                self._writers[camera] = writer
            self._log(f"{self._label(camera)} connected")
            self._dispatch(self._arbiter.connect(camera, now))

        elif kind == "detection" and camera is not None:
            try:
                detection = Detection(
                    camera=camera,
                    seq=int(message["seq"]),
                    phrase=str(message.get("phrase", "")),
                    rms_dbfs=float(message["rms_dbfs"]),
                    confidence=_optional_float(message.get("confidence")),
                    cutoff=_optional_float(message.get("cutoff")),
                )
            except (KeyError, TypeError, ValueError):
                return camera
            self._details[(camera, detection.seq)] = detection
            self._dispatch(self._arbiter.detection(detection, now))

        elif kind == "state" and camera is not None:
            self._dispatch(self._arbiter.state(camera, str(message.get("state", "")), now))

        elif kind == "presence":
            # Sent by the speaker bridge on behalf of a camera.
            self._arbiter.presence(str(message.get("camera", "")), bool(message.get("person")), now)

        self._reschedule()
        return camera

    # ------------------------------------------------------------------
    # Decisions
    # ------------------------------------------------------------------

    def _dispatch(self, decisions: List[Decision]) -> None:
        if not decisions:
            return

        windows: Dict[int, List[Decision]] = {}
        for decision in decisions:
            if decision.winner is not None:
                windows.setdefault(id(decision.scores), []).append(decision)
            else:
                self._log_single(decision)

        for window in windows.values():
            self._log_window(window)
            self._last_decision_at = window[0].at

        for decision in decisions:
            self._details.pop((decision.camera, decision.seq), None)
            writer = self._writers.get(decision.camera)
            if writer is None:
                continue
            reply = {"type": "decision", "seq": decision.seq, "grant": decision.grant, "reason": decision.reason, "winner": decision.winner}
            try:
                writer.write((json.dumps(reply) + "\n").encode("utf-8"))
            except (ConnectionError, OSError, RuntimeError):
                pass

    def _log_window(self, window: List[Decision]) -> None:
        if not self._log_decisions:
            return

        first = window[0]
        phrase = self._details[(first.camera, first.seq)].phrase if (first.camera, first.seq) in self._details else ""
        candidates = sorted(window, key=lambda decision: -first.scores.get(decision.camera, 0.0))
        parts = [f'"{phrase}": {self._label(first.winner or "")} answers']
        for decision in candidates:
            parts.append(f"{decision.camera} {self._describe(decision)}")
        if len(window) > 1:
            parts.append(f"arrived {first.spread_s * 1000:.0f} ms apart")
            if first.tie_break:
                parts.append(f"tie broken by {first.tie_break}")
        else:
            parts.append("no other camera heard it")
        self._log(" | ".join(parts))

    def _log_single(self, decision: Decision) -> None:
        if not self._log_decisions:
            return

        label = self._label(decision.camera)
        details = self._describe(decision, with_score=False)
        verb = "suppressed"
        if decision.reason == REASON_BUSY:
            holders = self._arbiter.holders(decision.camera, decision.at)
            if holders:
                why = ", ".join(f"{self._label(holder)} in active conversation ({state})" for holder, state in holders.items())
            else:
                why = "echo guard, a reply just ended"
        elif decision.reason == REASON_DUPLICATE:
            why = "duplicate, this wake word was just decided"
        elif decision.reason == REASON_SUPERSEDED:
            why = "replaced by a stronger detection from the same camera"
        elif decision.reason == REASON_UNCONFIGURED:
            verb, why = "allowed", "unknown camera, no arbitration"
        else:
            why = decision.reason

        line = f"{verb} {label}: {why} | {details}"
        if self._last_decision_at is not None and decision.reason in (REASON_BUSY, REASON_DUPLICATE):
            line += f" | {(decision.at - self._last_decision_at) * 1000:.0f} ms after the last decision"
        self._log(line)

    def _describe(self, decision: Decision, with_score: bool = True) -> str:
        detection = self._details.get((decision.camera, decision.seq))
        if detection is None:
            return "(no details)"

        parts = []
        if with_score and decision.camera in decision.scores:
            parts.append(f"score {decision.scores[decision.camera]:.1f} dB")
        parts.append(f"level {detection.rms_dbfs:.1f} dBFS")
        if detection.confidence is not None:
            parts.append(f"confidence {detection.confidence:.3f} ({normalised_confidence(detection.confidence, detection.cutoff) * 100:.0f}% above cutoff)")
        offset = self._offsets.get(decision.camera, 0.0)
        if offset:
            parts.append(f"offset {offset:+.1f} dB")
        if self._arbiter.is_present(decision.camera, decision.at):
            parts.append("sees a person")
        return ", ".join(parts)

    def _label(self, camera: str) -> str:
        name = self._names.get(camera)
        return f"{camera} ({name})" if name else camera

    # ------------------------------------------------------------------
    # Time
    # ------------------------------------------------------------------

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _reschedule(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

        deadline = self._arbiter.next_deadline()
        if deadline is not None:
            self._timer = asyncio.get_running_loop().call_at(deadline, self._on_timer)

    def _on_timer(self) -> None:
        self._timer = None
        self._dispatch(self._arbiter.tick(self._now()))
        self._reschedule()


def _optional_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _log(line: str) -> None:
    print(f"[arbiter] {line}", flush=True)


async def serve(runtime: Mapping[str, Any], socket_path: Path, ready: Optional[asyncio.Event] = None) -> None:
    service = ArbiterService(
        build_arbiter(runtime),
        names={camera["id"]: camera["name"] for camera in runtime["cameras"]},
        offsets={camera["id"]: float(camera["gain_offset_db"]) for camera in runtime["cameras"]},
        log=_log,
        log_decisions=bool(runtime["arbitration"].get("log_decisions", True)),
    )

    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists() or socket_path.is_symlink():
        socket_path.unlink()

    server = await asyncio.start_unix_server(service.handle_client, path=str(socket_path))
    os.chmod(socket_path, 0o600)

    options = runtime["arbitration"]
    _log(f"ready: {len(runtime['cameras'])} cameras, window {options['window_ms']} ms, tie margin {options['tie_margin_db']:g} dB, echo guard {options['echo_tail_ms']} ms")
    if ready is not None:
        ready.set()

    async with server:
        await server.serve_forever()


def main(argv: Optional[List[str]] = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 2:
        print("Usage: python3 -m ucv.arbiter RUNTIME_CONFIG_JSON SOCKET_PATH", file=sys.stderr)
        return 2

    runtime = json.loads(Path(arguments[0]).read_text(encoding="utf-8"))

    async def run() -> None:
        task = asyncio.ensure_future(serve(runtime, Path(arguments[1])))
        loop = asyncio.get_running_loop()
        for signal_number in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signal_number, task.cancel)
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
