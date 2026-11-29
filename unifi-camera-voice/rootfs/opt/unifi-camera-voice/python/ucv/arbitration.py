"""Decide which camera answers when several hear the same wake word.

This module is the decision core only. It performs no I/O and never reads a
clock: every call is given the current monotonic time and returns the
decisions that became due. The daemon around it supplies real time and
sockets; tests supply simulated timestamps.

Rules, per group of cameras that can hear each other:

* The first detection of a phrase opens a window. Detections from other
  cameras join it. The window closes after `window_s`, or as soon as every
  connected camera in the group has reported.
* The highest score wins. Scores within `tie_margin_db` of the best are a
  tie, broken by: a camera that currently sees a person, then score, then
  earliest arrival, then configuration order.
* The winner holds the floor until it reports idle. While any camera in the
  group holds the floor, and for `echo_tail_s` after one that spoke, every
  detection in the group is denied.
* For `duplicate_window_s` after a decision, further detections of the same
  phrase are denied. This catches a slower stream's late copy of an utterance.

Not thread-safe: call it from one thread or one event loop.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .scoring import score_db

STATE_IDLE = "idle"
STATE_LISTENING = "listening"
STATE_THINKING = "thinking"
STATE_SPEAKING = "speaking"
ACTIVE_STATES = frozenset({STATE_LISTENING, STATE_THINKING, STATE_SPEAKING})

REASON_WON = "won"
REASON_LOST = "lost"
REASON_BUSY = "busy"
REASON_DUPLICATE = "duplicate"
REASON_SUPERSEDED = "superseded"
REASON_UNCONFIGURED = "unconfigured"

TIE_PRESENCE = "presence"
TIE_SCORE = "score"
TIE_ARRIVAL = "arrival"
TIE_ORDER = "order"


@dataclass(frozen=True)
class CameraConfig:
    id: str
    group: str = "default"
    gain_offset_db: float = 0.0


@dataclass(frozen=True)
class Settings:
    window_s: float = 0.25
    tie_margin_db: float = 3.0
    # Kept below the tie margin: in the field, detector confidence did not
    # track distance, so it may nudge a near-tie but never outvote loudness.
    confidence_weight_db: float = 2.0
    echo_tail_s: float = 3.0
    presence_hold_s: float = 10.0
    # Same value as Home Assistant's WAKE_WORD_COOLDOWN.
    duplicate_window_s: float = 2.0
    # A granted camera that reports nothing this long did not start a pipeline.
    grant_confirm_s: float = 2.0
    # A camera holding the floor that reports nothing this long is presumed dead.
    floor_timeout_s: float = 180.0


@dataclass(frozen=True)
class Detection:
    camera: str
    seq: int
    phrase: str
    rms_dbfs: float
    confidence: Optional[float] = None
    cutoff: Optional[float] = None


@dataclass(frozen=True)
class Decision:
    """The answer to one detection. `grant` tells that camera whether to wake."""

    camera: str
    seq: int
    grant: bool
    reason: str
    at: float
    winner: Optional[str] = None
    scores: Mapping[str, float] = field(default_factory=dict)
    tie_break: Optional[str] = None
    # Time between the first and last arrival in the window: the stream skew.
    spread_s: float = 0.0


@dataclass
class _Candidate:
    detection: Detection
    score: float
    arrived_at: float


@dataclass
class _Window:
    phrase: str
    deadline: float
    candidates: Dict[str, _Candidate] = field(default_factory=dict)


@dataclass
class _Floor:
    since: float
    last_report: float
    confirmed: bool = False
    spoke: bool = False
    state: str = STATE_LISTENING


@dataclass
class _Group:
    cameras: List[str] = field(default_factory=list)
    windows: Dict[str, _Window] = field(default_factory=dict)
    floors: Dict[str, _Floor] = field(default_factory=dict)
    quiet_until: float = -math.inf
    duplicate_until: Dict[str, float] = field(default_factory=dict)


class Arbiter:
    def __init__(self, cameras: Sequence[CameraConfig], settings: Optional[Settings] = None) -> None:
        self.settings = settings or Settings()
        self._cameras: Dict[str, CameraConfig] = {}
        self._order: Dict[str, int] = {}
        self._groups: Dict[str, _Group] = {}
        self._connected: Set[str] = set()
        self._person_seen: Dict[str, float] = {}

        for index, camera in enumerate(cameras):
            if camera.id in self._cameras:
                raise ValueError(f"Duplicate camera id: {camera.id}")
            self._cameras[camera.id] = camera
            self._order[camera.id] = index
            self._groups.setdefault(camera.group, _Group()).cameras.append(camera.id)

    # ------------------------------------------------------------------
    # Inputs
    # ------------------------------------------------------------------

    def connect(self, camera: str, now: float) -> List[Decision]:
        """A camera's hook connected; it is now waited for before a window closes early."""
        decisions = self._advance(now)
        if camera in self._cameras:
            self._connected.add(camera)
        return decisions

    def disconnect(self, camera: str, now: float) -> List[Decision]:
        """A camera's hook went away: free its floor and stop waiting for it."""
        decisions = self._advance(now)
        self._connected.discard(camera)

        group = self._group_of(camera)
        if group is None:
            return decisions

        self._release(group, camera, now)
        for window in list(group.windows.values()):
            window.candidates.pop(camera, None)
            if not window.candidates:
                del group.windows[window.phrase]
            elif self._all_reported(group, window):
                decisions.extend(self._decide(group, window, now))

        return decisions

    def detection(self, detection: Detection, now: float) -> List[Decision]:
        """A camera heard a wake word. Returns every decision that is now due."""
        decisions = self._advance(now)

        config = self._cameras.get(detection.camera)
        group = self._group_of(detection.camera)
        if config is None or group is None:
            # Not ours to arbitrate. Never silence a camera we know nothing about.
            decisions.append(self._single(detection, True, REASON_UNCONFIGURED, now))
            return decisions

        self._connected.add(detection.camera)
        phrase = _phrase_key(detection.phrase)

        if self._is_busy(group, now):
            decisions.append(self._single(detection, False, REASON_BUSY, now))
            return decisions

        if now < group.duplicate_until.get(phrase, -math.inf):
            decisions.append(self._single(detection, False, REASON_DUPLICATE, now))
            return decisions

        score = score_db(
            detection.rms_dbfs,
            config.gain_offset_db,
            detection.confidence,
            detection.cutoff,
            self.settings.confidence_weight_db,
        )

        window = group.windows.get(phrase)
        if window is None:
            window = _Window(phrase=phrase, deadline=now + self.settings.window_s)
            group.windows[phrase] = window

        existing = window.candidates.get(detection.camera)
        if existing is None:
            window.candidates[detection.camera] = _Candidate(detection, score, now)
        elif score > existing.score:
            decisions.append(self._single(existing.detection, False, REASON_SUPERSEDED, now))
            window.candidates[detection.camera] = _Candidate(detection, score, existing.arrived_at)
        else:
            decisions.append(self._single(detection, False, REASON_SUPERSEDED, now))

        if self._all_reported(group, window):
            decisions.extend(self._decide(group, window, now))

        return decisions

    def state(self, camera: str, state: str, now: float) -> List[Decision]:
        """A camera reported its pipeline state: listening, thinking, speaking or idle."""
        decisions = self._advance(now)
        group = self._group_of(camera)
        if group is None:
            return decisions

        if state in ACTIVE_STATES:
            floor = group.floors.get(camera)
            if floor is None:
                # Not started by a wake word we granted: an announcement or a button.
                floor = _Floor(since=now, last_report=now)
                group.floors[camera] = floor
            floor.confirmed = True
            floor.last_report = now
            floor.state = state
            if state == STATE_SPEAKING:
                floor.spoke = True
        elif state == STATE_IDLE:
            self._release(group, camera, now)

        return decisions

    def presence(self, camera: str, person: bool, now: float) -> None:
        """A camera reported that it does (or no longer does) see a person.

        A sighting counts for `presence_hold_s`. Whoever feeds this is expected
        to repeat the report while the person stays in view.
        """
        if camera not in self._cameras:
            return
        if person:
            self._person_seen[camera] = now
        else:
            self._person_seen.pop(camera, None)

    def tick(self, now: float) -> List[Decision]:
        """Advance time. Call at or after `next_deadline()`."""
        return self._advance(now)

    def next_deadline(self) -> Optional[float]:
        """The earliest time at which `tick()` has something to do, if any."""
        deadlines: List[float] = []
        for group in self._groups.values():
            deadlines.extend(window.deadline for window in group.windows.values())
            deadlines.extend(self._floor_expiry(floor) for floor in group.floors.values())
        return min(deadlines) if deadlines else None

    # ------------------------------------------------------------------
    # Queries (for logs and tests)
    # ------------------------------------------------------------------

    def is_busy(self, camera: str, now: float) -> bool:
        """True while a detection from this camera would be denied as busy."""
        group = self._group_of(camera)
        if group is None:
            return False
        self._expire_floors(group, now)
        return self._is_busy(group, now)

    def holders(self, camera: str, now: float) -> Dict[str, str]:
        """The cameras in this camera's group that hold the floor, with their conversation state."""
        group = self._group_of(camera)
        if group is None:
            return {}
        self._expire_floors(group, now)
        return {holder: floor.state for holder, floor in group.floors.items()}

    def is_present(self, camera: str, now: float) -> bool:
        seen = self._person_seen.get(camera)
        return seen is not None and 0.0 <= (now - seen) <= self.settings.presence_hold_s

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _group_of(self, camera: str) -> Optional[_Group]:
        config = self._cameras.get(camera)
        return self._groups[config.group] if config is not None else None

    def _single(self, detection: Detection, grant: bool, reason: str, now: float) -> Decision:
        return Decision(camera=detection.camera, seq=detection.seq, grant=grant, reason=reason, at=now)

    def _floor_expiry(self, floor: _Floor) -> float:
        if floor.confirmed:
            return floor.last_report + self.settings.floor_timeout_s
        return floor.since + self.settings.grant_confirm_s

    def _expire_floors(self, group: _Group, now: float) -> None:
        for camera, floor in list(group.floors.items()):
            if now >= self._floor_expiry(floor):
                del group.floors[camera]

    def _is_busy(self, group: _Group, now: float) -> bool:
        return bool(group.floors) or now < group.quiet_until

    def _release(self, group: _Group, camera: str, now: float) -> None:
        floor = group.floors.pop(camera, None)
        if floor is not None and floor.spoke:
            group.quiet_until = max(group.quiet_until, now + self.settings.echo_tail_s)

    def _all_reported(self, group: _Group, window: _Window) -> bool:
        waiting_for = [camera for camera in group.cameras if camera in self._connected]
        return all(camera in window.candidates for camera in waiting_for)

    def _advance(self, now: float) -> List[Decision]:
        decisions: List[Decision] = []
        for group in self._groups.values():
            self._expire_floors(group, now)
            for window in sorted(group.windows.values(), key=lambda item: item.deadline):
                if window.deadline <= now:
                    decisions.extend(self._decide(group, window, now))
        return decisions

    def _decide(self, group: _Group, window: _Window, now: float) -> List[Decision]:
        group.windows.pop(window.phrase, None)
        candidates = list(window.candidates.values())
        if not candidates:
            return []

        scores = {candidate.detection.camera: round(candidate.score, 2) for candidate in candidates}
        arrivals = [candidate.arrived_at for candidate in candidates]
        spread = max(arrivals) - min(arrivals)

        def decision(candidate: _Candidate, grant: bool, reason: str, winner: Optional[str], tie_break: Optional[str]) -> Decision:
            return Decision(
                camera=candidate.detection.camera,
                seq=candidate.detection.seq,
                grant=grant,
                reason=reason,
                at=now,
                winner=winner,
                scores=scores,
                tie_break=tie_break,
                spread_s=spread,
            )

        if self._is_busy(group, now):
            # Another phrase's window was decided, or a camera started speaking, meanwhile.
            return [decision(candidate, False, REASON_BUSY, None, None) for candidate in candidates]

        best = max(candidate.score for candidate in candidates)
        margin = max(0.0, self.settings.tie_margin_db)
        contenders = [candidate for candidate in candidates if (best - candidate.score) <= margin]

        tie_break: Optional[str] = None
        if len(contenders) == 1:
            winner = contenders[0]
        else:
            winner, tie_break = self._break_tie(contenders, now)

        winner_id = winner.detection.camera
        group.floors[winner_id] = _Floor(since=now, last_report=now)
        group.duplicate_until[window.phrase] = now + self.settings.duplicate_window_s

        return [
            decision(
                candidate,
                candidate is winner,
                REASON_WON if candidate is winner else REASON_LOST,
                winner_id,
                tie_break,
            )
            for candidate in candidates
        ]

    def _break_tie(self, contenders: List[_Candidate], now: float) -> Tuple[_Candidate, str]:
        present = [candidate for candidate in contenders if self.is_present(candidate.detection.camera, now)]
        if len(present) == 1:
            return present[0], TIE_PRESENCE

        # Presence did not single one out: compare those who see a person, or everyone.
        pool = present or contenders

        best = max(candidate.score for candidate in pool)
        pool = [candidate for candidate in pool if candidate.score == best]
        if len(pool) == 1:
            return pool[0], TIE_SCORE

        earliest = min(candidate.arrived_at for candidate in pool)
        pool = [candidate for candidate in pool if candidate.arrived_at == earliest]
        if len(pool) == 1:
            return pool[0], TIE_ARRIVAL

        return min(pool, key=lambda candidate: self._order[candidate.detection.camera]), TIE_ORDER


def _phrase_key(phrase: str) -> str:
    return " ".join(phrase.lower().split())
