import struct

import pytest

from ucv.scoring import (
    SILENCE_DBFS,
    EnergyWindow,
    normalised_confidence,
    rms_dbfs,
    score_db,
    sum_squares,
)

SAMPLE_RATE = 16000


def pcm(amplitude: int, samples: int) -> bytes:
    """A square wave: constant magnitude, so its RMS equals the amplitude."""
    return struct.pack(f"<{samples}h", *[amplitude if index % 2 else -amplitude for index in range(samples)])


def test_sum_squares_counts_samples_and_energy():
    assert sum_squares(struct.pack("<3h", 3, -4, 0)) == (3, 25)


def test_sum_squares_ignores_a_trailing_odd_byte_and_empty_input():
    assert sum_squares(struct.pack("<2h", 1, 2) + b"\x7f") == (2, 5)
    assert sum_squares(b"") == (0, 0)
    assert sum_squares(b"\x01") == (0, 0)


def test_full_scale_is_zero_dbfs_and_half_scale_is_six_below():
    full = rms_dbfs(*sum_squares(pcm(32767, 1600)))
    half = rms_dbfs(*sum_squares(pcm(16384, 1600)))

    assert full == pytest.approx(0.0, abs=0.01)
    assert half == pytest.approx(-6.02, abs=0.01)


def test_silence_and_no_audio_report_the_floor():
    assert rms_dbfs(*sum_squares(pcm(0, 1600))) == SILENCE_DBFS
    assert rms_dbfs(0, 0) == SILENCE_DBFS


def test_confidence_is_rescaled_from_the_cutoff_upward():
    assert normalised_confidence(0.97, 0.97) == pytest.approx(0.0)
    assert normalised_confidence(0.985, 0.97) == pytest.approx(0.5)
    assert normalised_confidence(1.0, 0.97) == pytest.approx(1.0)


def test_confidence_is_clamped_and_zero_when_unavailable():
    assert normalised_confidence(0.5, 0.97) == 0.0
    assert normalised_confidence(1.2, 0.97) == 1.0
    assert normalised_confidence(None, 0.97) == 0.0
    assert normalised_confidence(0.99, None) == 0.0
    assert normalised_confidence(1.0, 1.0) == 0.0


def test_score_adds_energy_offset_and_weighted_confidence():
    assert score_db(-30.0) == pytest.approx(-30.0)
    assert score_db(-30.0, gain_offset_db=4.0) == pytest.approx(-26.0)
    assert score_db(-30.0, 4.0, probability=1.0, cutoff=0.97, confidence_weight_db=6.0) == pytest.approx(-20.0)
    assert score_db(-30.0, 0.0, probability=0.985, cutoff=0.97, confidence_weight_db=6.0) == pytest.approx(-27.0)
    assert score_db(-30.0, 0.0, probability=1.0, cutoff=0.97, confidence_weight_db=0.0) == pytest.approx(-30.0)


def test_energy_window_reports_only_the_most_recent_audio():
    window = EnergyWindow(window_ms=1000, sample_rate=SAMPLE_RATE)

    for _ in range(10):  # one second of loud audio in 100 ms chunks
        window.add(pcm(16384, 1600))
    assert window.level_dbfs() == pytest.approx(-6.02, abs=0.01)

    for _ in range(10):  # then one second of quiet audio pushes it all out
        window.add(pcm(1638, 1600))
    assert window.level_dbfs() == pytest.approx(-26.02, abs=0.01)


def test_energy_window_mixes_what_is_still_inside_it():
    window = EnergyWindow(window_ms=1000, sample_rate=SAMPLE_RATE)
    window.add(pcm(16384, 8000))
    window.add(pcm(0, 8000))

    # Half the window at -6 dBFS and half silent: 3 dB below the loud half.
    assert window.level_dbfs() == pytest.approx(-9.03, abs=0.01)


def test_energy_window_before_any_audio_and_after_clear():
    window = EnergyWindow(window_ms=500)
    assert window.level_dbfs() == SILENCE_DBFS

    window.add(pcm(16384, 1600))
    window.clear()
    assert window.level_dbfs() == SILENCE_DBFS


def test_energy_window_rejects_nonsense_sizes():
    with pytest.raises(ValueError):
        EnergyWindow(window_ms=0)
    with pytest.raises(ValueError):
        EnergyWindow(window_ms=1000, sample_rate=0)
