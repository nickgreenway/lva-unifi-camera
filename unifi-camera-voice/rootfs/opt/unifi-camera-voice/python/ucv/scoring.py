"""Score a wake-word detection so cameras can be ranked by how well they heard it.

Everything here is pure arithmetic on 16-bit mono PCM and plain numbers. The
score is expressed in decibels so that the calibration offset, the confidence
weight and the tie margin all share one unit.
"""

from __future__ import annotations

import math
import sys
from array import array
from collections import deque
from typing import Deque, Optional, Tuple

FULL_SCALE = 32768.0
SILENCE_DBFS = -96.0
BYTES_PER_SAMPLE = 2


def sum_squares(pcm: bytes) -> Tuple[int, int]:
    """Return (sample count, sum of squared samples) for 16-bit little-endian mono PCM.

    A trailing odd byte is ignored.
    """
    usable = len(pcm) - (len(pcm) % BYTES_PER_SAMPLE)
    if usable <= 0:
        return 0, 0

    samples = array("h")
    samples.frombytes(pcm[:usable])
    if sys.byteorder == "big":
        samples.byteswap()

    return len(samples), sum(sample * sample for sample in samples)


def rms_dbfs(sample_count: int, squares: int) -> float:
    """Convert a sample count and sum of squares to RMS level in dB relative to full scale."""
    if sample_count <= 0 or squares <= 0:
        return SILENCE_DBFS

    rms = math.sqrt(squares / sample_count)
    return max(SILENCE_DBFS, 20.0 * math.log10(rms / FULL_SCALE))


def normalised_confidence(probability: Optional[float], cutoff: Optional[float]) -> float:
    """Rescale a wake-word probability to 0..1 over the range above its cutoff.

    Models only fire above their cutoff (0.97 for some), so the raw value sits
    in a narrow band. Returns 0 when the engine does not report a probability.
    """
    if probability is None or cutoff is None:
        return 0.0
    if cutoff >= 1.0:
        return 0.0

    return min(1.0, max(0.0, (probability - cutoff) / (1.0 - cutoff)))


def score_db(
    level_dbfs: float,
    gain_offset_db: float = 0.0,
    probability: Optional[float] = None,
    cutoff: Optional[float] = None,
    confidence_weight_db: float = 2.0,
) -> float:
    """Combine speech energy, per-camera calibration and wake confidence into one score."""
    return level_dbfs + gain_offset_db + confidence_weight_db * normalised_confidence(probability, cutoff)


class EnergyWindow:
    """Rolling energy of the most recent stretch of audio.

    Feed it every chunk as it arrives; read `level_dbfs()` at the moment of a
    detection to get the RMS over the wake-word window.
    """

    def __init__(self, window_ms: int, sample_rate: int = 16000) -> None:
        if window_ms <= 0 or sample_rate <= 0:
            raise ValueError("window_ms and sample_rate must be positive")

        self._window_samples = max(1, (window_ms * sample_rate) // 1000)
        self._chunks: Deque[Tuple[int, int]] = deque()
        self._count = 0
        self._squares = 0

    def add(self, pcm: bytes) -> None:
        count, squares = sum_squares(pcm)
        if count == 0:
            return

        self._chunks.append((count, squares))
        self._count += count
        self._squares += squares

        # Drop whole chunks from the front while the rest still covers the window.
        while self._chunks and (self._count - self._chunks[0][0]) >= self._window_samples:
            old_count, old_squares = self._chunks.popleft()
            self._count -= old_count
            self._squares -= old_squares

    def level_dbfs(self) -> float:
        return rms_dbfs(self._count, self._squares)

    def clear(self) -> None:
        self._chunks.clear()
        self._count = 0
        self._squares = 0
