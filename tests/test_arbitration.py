"""Simulated detections with explicit timestamps and scores.

Times are seconds on an arbitrary monotonic clock. Levels are dBFS, so a
larger (less negative) number means the camera heard the speaker better.
The scenario numbers refer to the test plan in BUILD.md, section 6.
"""

import itertools

import pytest

from ucv.arbitration import (
    REASON_BUSY,
    REASON_DUPLICATE,
    REASON_LOST,
    REASON_SUPERSEDED,
    REASON_UNCONFIGURED,
    REASON_WON,
    STATE_IDLE,
    STATE_LISTENING,
    STATE_SPEAKING,
    STATE_THINKING,
    TIE_ARRIVAL,
    TIE_ORDER,
    TIE_PRESENCE,
    TIE_SCORE,
    Arbiter,
    CameraConfig,
    Detection,
    Settings,
)

LIVING = "living_room"
KITCHEN = "kitchen"
HALL = "hall"

_seq = itertools.count(1)


def heard(camera, level, phrase="Hey Jarvis", confidence=None, cutoff=None):
    return Detection(camera=camera, seq=next(_seq), phrase=phrase, rms_dbfs=level, confidence=confidence, cutoff=cutoff)


def make(cameras=(LIVING, KITCHEN), settings=None, connected=None):
    configs = [camera if isinstance(camera, CameraConfig) else CameraConfig(camera) for camera in cameras]
    arbiter = Arbiter(configs, settings)
    for config in configs:
        if connected is None or config.id in connected:
            arbiter.connect(config.id, 0.0)
    return arbiter


def by_camera(decisions):
    result = {decision.camera: decision for decision in decisions}
    assert len(result) == len(decisions), "more than one decision for a camera"
    return result


def granted(decisions):
    return [decision.camera for decision in decisions if decision.grant]


# --- 1: one camera hears it --------------------------------------------------


def test_single_detection_is_granted_when_the_window_closes():
    arbiter = make()

    assert arbiter.detection(heard(LIVING, -28.0), 10.0) == []
    assert arbiter.next_deadline() == pytest.approx(10.25)
    assert arbiter.tick(10.24) == []

    (decision,) = arbiter.tick(10.25)
    assert (decision.camera, decision.grant, decision.reason) == (LIVING, True, REASON_WON)
    assert decision.winner == LIVING
    assert decision.at == pytest.approx(10.25)


def test_a_late_tick_still_decides():
    arbiter = make()
    arbiter.detection(heard(LIVING, -28.0), 10.0)

    assert granted(arbiter.tick(11.7)) == [LIVING]


# --- 2: two cameras, clear winner --------------------------------------------


def test_higher_score_wins_and_the_other_is_denied():
    arbiter = make(cameras=(LIVING, KITCHEN, HALL))

    assert arbiter.detection(heard(LIVING, -24.0), 0.00) == []
    assert arbiter.detection(heard(KITCHEN, -31.0), 0.10) == []

    decisions = by_camera(arbiter.tick(0.25))
    assert decisions[LIVING].grant is True
    assert decisions[LIVING].reason == REASON_WON
    assert decisions[KITCHEN].grant is False
    assert decisions[KITCHEN].reason == REASON_LOST
    assert decisions[KITCHEN].winner == LIVING
    assert decisions[KITCHEN].scores == {LIVING: -24.0, KITCHEN: -31.0}
    assert decisions[KITCHEN].tie_break is None
    assert decisions[KITCHEN].spread_s == pytest.approx(0.10)


def test_the_later_arrival_can_win():
    arbiter = make(cameras=(LIVING, KITCHEN, HALL))
    arbiter.detection(heard(LIVING, -33.0), 0.00)
    arbiter.detection(heard(KITCHEN, -22.0), 0.20)

    assert granted(arbiter.tick(0.25)) == [KITCHEN]


# --- 3: early close ----------------------------------------------------------


def test_decides_as_soon_as_every_connected_camera_has_reported():
    arbiter = make()
    arbiter.detection(heard(LIVING, -24.0), 5.00)

    decisions = by_camera(arbiter.detection(heard(KITCHEN, -31.0), 5.08))

    assert decisions[LIVING].grant is True
    assert decisions[KITCHEN].grant is False
    assert decisions[LIVING].at == pytest.approx(5.08)
    assert arbiter.tick(5.25) == []


# --- 4: late copy of the same utterance --------------------------------------


def test_a_copy_arriving_after_the_decision_is_denied():
    arbiter = make()
    arbiter.detection(heard(LIVING, -30.0), 0.00)
    assert granted(arbiter.tick(0.25)) == [LIVING]

    (late,) = arbiter.detection(heard(KITCHEN, -20.0), 0.60)

    assert late.grant is False
    assert late.reason == REASON_BUSY


def test_a_late_copy_is_a_duplicate_even_if_the_winner_already_went_idle():
    arbiter = make()
    arbiter.detection(heard(LIVING, -30.0), 0.00)
    arbiter.tick(0.25)
    arbiter.state(LIVING, STATE_LISTENING, 0.26)
    arbiter.state(LIVING, STATE_IDLE, 0.30)  # pipeline ended at once, nothing was spoken

    (late,) = arbiter.detection(heard(KITCHEN, -20.0), 0.60)
    assert late.grant is False
    assert late.reason == REASON_DUPLICATE

    # Once the duplicate window has passed, the same phrase is a new utterance.
    assert arbiter.detection(heard(KITCHEN, -20.0), 2.30) == []
    assert granted(arbiter.tick(2.55)) == [KITCHEN]


def test_a_detection_past_the_deadline_closes_the_old_window_first():
    arbiter = make()
    arbiter.detection(heard(LIVING, -30.0), 0.00)

    # No tick happened; the kitchen's copy arrives after the window should have closed.
    decisions = by_camera(arbiter.detection(heard(KITCHEN, -20.0), 0.40))

    assert decisions[LIVING].grant is True
    assert decisions[KITCHEN].grant is False


# --- 5, 6, 7: tie-break ------------------------------------------------------


def test_a_tie_goes_to_the_camera_that_sees_a_person():
    arbiter = make()
    arbiter.presence(KITCHEN, True, 98.0)
    arbiter.detection(heard(LIVING, -25.0), 100.0)

    decisions = by_camera(arbiter.detection(heard(KITCHEN, -26.5), 100.05))

    assert decisions[KITCHEN].grant is True
    assert decisions[KITCHEN].tie_break == TIE_PRESENCE
    assert decisions[LIVING].reason == REASON_LOST


def test_presence_does_not_override_a_clear_margin():
    arbiter = make()
    arbiter.presence(KITCHEN, True, 98.0)
    arbiter.detection(heard(LIVING, -20.0), 100.0)

    decisions = by_camera(arbiter.detection(heard(KITCHEN, -26.5), 100.05))

    assert decisions[LIVING].grant is True
    assert decisions[LIVING].tie_break is None


def test_the_tie_margin_is_inclusive_and_configurable():
    for margin, expected in ((3.0, KITCHEN), (2.9, LIVING)):
        arbiter = make(settings=Settings(tie_margin_db=margin))
        arbiter.presence(KITCHEN, True, 0.0)
        arbiter.detection(heard(LIVING, -25.0), 1.0)

        assert granted(arbiter.detection(heard(KITCHEN, -28.0), 1.0)) == [expected]


@pytest.mark.parametrize("both_present", [True, False])
def test_a_tie_that_presence_cannot_split_goes_to_the_higher_score(both_present):
    arbiter = make()
    if both_present:
        arbiter.presence(LIVING, True, 99.0)
        arbiter.presence(KITCHEN, True, 99.0)
    arbiter.detection(heard(KITCHEN, -26.0), 100.0)

    decisions = by_camera(arbiter.detection(heard(LIVING, -25.0), 100.1))

    assert decisions[LIVING].grant is True
    assert decisions[LIVING].tie_break == TIE_SCORE


def test_equal_scores_go_to_the_earlier_arrival_then_to_list_order():
    arbiter = make()
    arbiter.detection(heard(KITCHEN, -25.0), 1.00)
    decisions = by_camera(arbiter.detection(heard(LIVING, -25.0), 1.05))
    assert decisions[KITCHEN].grant is True
    assert decisions[KITCHEN].tie_break == TIE_ARRIVAL

    arbiter = make()
    arbiter.detection(heard(KITCHEN, -25.0), 1.00)
    decisions = by_camera(arbiter.detection(heard(LIVING, -25.0), 1.00))
    assert decisions[LIVING].grant is True
    assert decisions[LIVING].tie_break == TIE_ORDER


def test_presence_narrows_a_three_way_tie_before_score_decides():
    arbiter = make(cameras=(LIVING, KITCHEN, HALL))
    arbiter.presence(KITCHEN, True, 9.0)
    arbiter.presence(HALL, True, 9.0)
    arbiter.detection(heard(LIVING, -24.0), 10.0)
    arbiter.detection(heard(KITCHEN, -26.0), 10.0)

    decisions = by_camera(arbiter.detection(heard(HALL, -25.0), 10.0))

    assert granted(decisions.values()) == [HALL]


def test_stale_or_cleared_presence_is_ignored():
    arbiter = make()
    arbiter.presence(KITCHEN, True, 0.0)
    assert arbiter.is_present(KITCHEN, 10.0) is True
    assert arbiter.is_present(KITCHEN, 10.1) is False

    arbiter.detection(heard(LIVING, -25.0), 20.0)
    assert granted(arbiter.detection(heard(KITCHEN, -26.5), 20.0)) == [LIVING]

    arbiter = make()
    arbiter.presence(KITCHEN, True, 99.0)
    arbiter.presence(KITCHEN, False, 99.5)
    arbiter.detection(heard(LIVING, -25.0), 100.0)
    assert granted(arbiter.detection(heard(KITCHEN, -26.5), 100.0)) == [LIVING]


# --- 8: calibration ----------------------------------------------------------


def test_gain_offset_flips_the_winner():
    plain = make()
    plain.detection(heard(LIVING, -25.0), 0.0)
    assert granted(plain.detection(heard(KITCHEN, -30.0), 0.0)) == [LIVING]

    calibrated = make(cameras=(CameraConfig(LIVING), CameraConfig(KITCHEN, gain_offset_db=9.0)))
    calibrated.detection(heard(LIVING, -25.0), 0.0)
    decisions = by_camera(calibrated.detection(heard(KITCHEN, -30.0), 0.0))

    assert decisions[KITCHEN].grant is True
    assert decisions[KITCHEN].scores == {LIVING: -25.0, KITCHEN: -21.0}


# --- 9: one camera, two detections in a window --------------------------------


def test_a_stronger_repeat_replaces_the_first_detection():
    arbiter = make()
    first = heard(LIVING, -30.0)
    second = heard(LIVING, -26.0)
    arbiter.detection(first, 0.00)

    (superseded,) = arbiter.detection(second, 0.10)
    assert (superseded.seq, superseded.grant, superseded.reason) == (first.seq, False, REASON_SUPERSEDED)

    (decision,) = arbiter.tick(0.25)
    assert (decision.seq, decision.grant) == (second.seq, True)
    assert decision.scores == {LIVING: -26.0}


def test_a_weaker_repeat_is_dropped():
    arbiter = make()
    first = heard(LIVING, -26.0)
    second = heard(LIVING, -30.0)
    arbiter.detection(first, 0.00)

    (superseded,) = arbiter.detection(second, 0.10)
    assert (superseded.seq, superseded.reason) == (second.seq, REASON_SUPERSEDED)

    (decision,) = arbiter.tick(0.25)
    assert (decision.seq, decision.grant) == (first.seq, True)


# --- 10, 11: the floor and the echo tail --------------------------------------


def conversation(arbiter, winner=LIVING, start=0.0):
    """Run a wake word through to the winner speaking. Returns the time it started speaking."""
    arbiter.detection(heard(winner, -25.0), start)
    assert granted(arbiter.tick(start + 0.25)) == [winner]
    arbiter.state(winner, STATE_LISTENING, start + 0.3)
    arbiter.state(winner, STATE_THINKING, start + 4.0)
    arbiter.state(winner, STATE_SPEAKING, start + 6.0)
    return start + 6.0


def test_detections_are_denied_while_the_winner_listens_thinks_and_speaks():
    arbiter = make()
    arbiter.detection(heard(LIVING, -25.0), 0.0)
    arbiter.tick(0.25)

    arbiter.state(LIVING, STATE_LISTENING, 0.3)
    (decision,) = arbiter.detection(heard(KITCHEN, -10.0), 3.0)
    assert (decision.grant, decision.reason) == (False, REASON_BUSY)

    arbiter.state(LIVING, STATE_THINKING, 4.0)
    (decision,) = arbiter.detection(heard(KITCHEN, -10.0), 5.0)
    assert (decision.grant, decision.reason) == (False, REASON_BUSY)

    arbiter.state(LIVING, STATE_SPEAKING, 6.0)
    (decision,) = arbiter.detection(heard(KITCHEN, -10.0), 8.0)
    assert (decision.grant, decision.reason) == (False, REASON_BUSY)

    # The speaking camera triggering on its own reply is denied too.
    (decision,) = arbiter.detection(heard(LIVING, -10.0), 8.5)
    assert (decision.grant, decision.reason) == (False, REASON_BUSY)


def test_the_group_stays_quiet_for_the_echo_tail_after_a_reply():
    arbiter = make()
    conversation(arbiter)
    arbiter.state(LIVING, STATE_IDLE, 10.0)

    (decision,) = arbiter.detection(heard(KITCHEN, -20.0), 12.9)
    assert (decision.grant, decision.reason) == (False, REASON_BUSY)
    assert arbiter.is_busy(LIVING, 12.9) is True

    assert arbiter.is_busy(LIVING, 13.0) is False
    assert arbiter.detection(heard(KITCHEN, -20.0), 13.0) == []
    assert granted(arbiter.tick(13.25)) == [KITCHEN]


def test_the_floor_holder_and_its_state_can_be_named():
    arbiter = make()
    assert arbiter.holders(LIVING, 0.0) == {}

    arbiter.detection(heard(KITCHEN, -25.0), 0.0)
    arbiter.tick(0.25)
    assert arbiter.holders(LIVING, 0.3) == {KITCHEN: STATE_LISTENING}

    arbiter.state(KITCHEN, STATE_SPEAKING, 4.0)
    assert arbiter.holders(LIVING, 4.1) == {KITCHEN: STATE_SPEAKING}

    arbiter.state(KITCHEN, STATE_LISTENING, 8.0)  # a follow-up turn
    assert arbiter.holders(LIVING, 8.1) == {KITCHEN: STATE_LISTENING}

    arbiter.state(KITCHEN, STATE_IDLE, 12.0)
    assert arbiter.holders(LIVING, 12.1) == {}


def test_no_echo_tail_when_nothing_was_spoken():
    arbiter = make()
    arbiter.detection(heard(LIVING, -25.0), 0.0)
    arbiter.tick(0.25)
    arbiter.state(LIVING, STATE_LISTENING, 0.3)
    arbiter.state(LIVING, STATE_IDLE, 5.0)

    assert arbiter.is_busy(KITCHEN, 5.0) is False


def test_a_follow_up_turn_keeps_the_floor():
    arbiter = make()
    conversation(arbiter)
    # Reply finished and the mic reopened on the same camera without a wake word.
    arbiter.state(LIVING, STATE_LISTENING, 10.0)

    (decision,) = arbiter.detection(heard(KITCHEN, -20.0), 11.0)
    assert decision.reason == REASON_BUSY

    arbiter.state(LIVING, STATE_SPEAKING, 14.0)
    arbiter.state(LIVING, STATE_IDLE, 17.0)
    assert arbiter.is_busy(KITCHEN, 19.9) is True
    assert arbiter.is_busy(KITCHEN, 20.0) is False


# --- 12: the floor cannot get stuck -------------------------------------------


def test_the_floor_is_released_when_the_winner_disconnects():
    arbiter = make()
    arbiter.detection(heard(LIVING, -25.0), 0.0)
    arbiter.tick(0.25)
    arbiter.state(LIVING, STATE_LISTENING, 0.3)

    arbiter.disconnect(LIVING, 5.0)

    assert arbiter.is_busy(KITCHEN, 5.0) is False
    # The living room is no longer waited for, so the kitchen is decided at once.
    assert granted(arbiter.detection(heard(KITCHEN, -25.0), 5.1)) == [KITCHEN]


def test_a_speaking_camera_that_disconnects_still_leaves_an_echo_tail():
    arbiter = make()
    conversation(arbiter)

    arbiter.disconnect(LIVING, 8.0)

    assert arbiter.is_busy(KITCHEN, 10.9) is True
    assert arbiter.is_busy(KITCHEN, 11.0) is False


def test_a_grant_that_starts_nothing_is_released_quickly():
    arbiter = make()
    arbiter.detection(heard(LIVING, -25.0), 0.0)
    arbiter.tick(0.25)  # granted, but the camera never reports a state (muted, for example)

    assert arbiter.next_deadline() == pytest.approx(2.25)
    assert arbiter.is_busy(KITCHEN, 2.2) is True
    assert arbiter.is_busy(KITCHEN, 2.25) is False


def test_a_camera_that_goes_silent_mid_pipeline_is_timed_out():
    arbiter = make()
    arbiter.detection(heard(LIVING, -25.0), 0.0)
    arbiter.tick(0.25)
    arbiter.state(LIVING, STATE_LISTENING, 0.3)

    assert arbiter.next_deadline() == pytest.approx(180.3)
    assert arbiter.is_busy(KITCHEN, 180.2) is True
    assert arbiter.tick(180.3) == []
    assert arbiter.is_busy(KITCHEN, 180.3) is False
    assert arbiter.next_deadline() is None


def test_each_report_restarts_the_silence_timeout():
    arbiter = make()
    arbiter.detection(heard(LIVING, -25.0), 0.0)
    arbiter.tick(0.25)
    arbiter.state(LIVING, STATE_LISTENING, 0.3)
    arbiter.state(LIVING, STATE_SPEAKING, 100.0)

    assert arbiter.is_busy(KITCHEN, 200.0) is True
    assert arbiter.next_deadline() == pytest.approx(280.0)


# --- 13: announcements -------------------------------------------------------


def test_an_announcement_on_one_camera_silences_the_group():
    arbiter = make()
    arbiter.state(KITCHEN, STATE_SPEAKING, 100.0)  # no wake word involved

    (decision,) = arbiter.detection(heard(LIVING, -20.0), 101.0)
    assert (decision.grant, decision.reason) == (False, REASON_BUSY)

    arbiter.state(KITCHEN, STATE_IDLE, 105.0)
    (decision,) = arbiter.detection(heard(LIVING, -20.0), 107.0)
    assert decision.reason == REASON_BUSY

    assert arbiter.detection(heard(LIVING, -20.0), 108.5) == []
    assert granted(arbiter.tick(108.75)) == [LIVING]


def test_an_announcement_starting_inside_a_window_cancels_it():
    arbiter = make()
    arbiter.detection(heard(LIVING, -20.0), 50.0)
    arbiter.state(KITCHEN, STATE_SPEAKING, 50.1)

    (decision,) = arbiter.tick(50.25)
    assert (decision.camera, decision.grant, decision.reason) == (LIVING, False, REASON_BUSY)


# --- 14, 15: groups and phrases ----------------------------------------------


def test_cameras_in_different_groups_do_not_compete():
    arbiter = make(cameras=(CameraConfig(LIVING, group="downstairs"), CameraConfig(HALL, group="upstairs")))

    first = arbiter.detection(heard(LIVING, -25.0), 0.0)
    second = arbiter.detection(heard(HALL, -40.0), 0.05)

    assert granted(first) == [LIVING]
    assert granted(second) == [HALL]

    arbiter.state(LIVING, STATE_SPEAKING, 1.0)
    assert arbiter.is_busy(LIVING, 1.5) is True
    assert arbiter.is_busy(HALL, 3.0) is False


def test_different_phrases_get_separate_windows_but_share_one_floor():
    arbiter = make(cameras=(LIVING, KITCHEN, HALL))
    arbiter.detection(heard(LIVING, -30.0, phrase="Hey Jarvis"), 0.00)
    arbiter.detection(heard(KITCHEN, -20.0, phrase="Okay Nabu"), 0.10)

    (first,) = arbiter.tick(0.25)
    assert (first.camera, first.grant) == (LIVING, True)
    assert first.scores == {LIVING: -30.0}

    (second,) = arbiter.tick(0.35)
    assert (second.camera, second.grant, second.reason) == (KITCHEN, False, REASON_BUSY)


def test_phrase_matching_ignores_case_and_spacing():
    arbiter = make()
    arbiter.detection(heard(LIVING, -25.0, phrase="Hey Jarvis"), 0.0)

    decisions = by_camera(arbiter.detection(heard(KITCHEN, -30.0, phrase=" hey  jarvis "), 0.1))

    assert decisions[LIVING].grant is True
    assert decisions[KITCHEN].reason == REASON_LOST


# --- 16: cameras that are not connected ---------------------------------------


def test_a_camera_that_never_connected_is_not_waited_for():
    arbiter = make(connected={LIVING})

    assert granted(arbiter.detection(heard(LIVING, -25.0), 0.0)) == [LIVING]


def test_a_disconnect_inside_a_window_can_complete_it():
    arbiter = make(cameras=(LIVING, KITCHEN, HALL))
    arbiter.detection(heard(LIVING, -25.0), 0.00)
    arbiter.detection(heard(KITCHEN, -30.0), 0.05)

    decisions = by_camera(arbiter.disconnect(HALL, 0.10))

    assert decisions[LIVING].grant is True
    assert decisions[KITCHEN].grant is False


def test_a_candidate_that_disconnects_is_withdrawn():
    arbiter = make(cameras=(LIVING, KITCHEN, HALL))
    arbiter.detection(heard(LIVING, -20.0), 0.00)
    arbiter.detection(heard(KITCHEN, -30.0), 0.05)

    assert arbiter.disconnect(LIVING, 0.10) == []
    assert granted(arbiter.tick(0.25)) == [KITCHEN]


def test_a_detection_counts_as_connecting():
    arbiter = make(connected=set())
    arbiter.detection(heard(KITCHEN, -25.0), 0.0)
    arbiter.state(KITCHEN, STATE_LISTENING, 0.1)
    arbiter.state(KITCHEN, STATE_IDLE, 1.0)

    # The kitchen is now known to be alive, so the living room waits for it.
    assert arbiter.detection(heard(LIVING, -25.0), 10.0) == []
    assert granted(arbiter.tick(10.25)) == [LIVING]


# --- 17: confidence ----------------------------------------------------------


def test_confidence_adds_to_the_score_when_the_engine_reports_it():
    arbiter = make(settings=Settings(tie_margin_db=0.0, confidence_weight_db=6.0))
    arbiter.detection(heard(LIVING, -25.0, confidence=0.97, cutoff=0.97), 0.0)

    decisions = by_camera(arbiter.detection(heard(KITCHEN, -27.0, confidence=1.0, cutoff=0.97), 0.0))

    assert decisions[KITCHEN].grant is True
    assert decisions[KITCHEN].scores == {LIVING: -25.0, KITCHEN: -21.0}


def test_without_confidence_the_score_is_energy_alone():
    arbiter = make(settings=Settings(tie_margin_db=0.0))
    arbiter.detection(heard(LIVING, -25.0), 0.0)

    decisions = by_camera(arbiter.detection(heard(KITCHEN, -27.0), 0.0))

    assert decisions[LIVING].grant is True
    assert decisions[LIVING].scores == {LIVING: -25.0, KITCHEN: -27.0}


def test_by_default_confidence_cannot_outvote_loudness():
    """Measured on two ceiling cameras: the far one was the more confident."""
    arbiter = make()
    arbiter.detection(heard(LIVING, -40.8, confidence=0.92, cutoff=0.80), 0.000)

    decisions = by_camera(arbiter.detection(heard(KITCHEN, -22.0, confidence=0.83, cutoff=0.80), 0.060))

    assert decisions[KITCHEN].grant is True
    assert decisions[KITCHEN].tie_break is None
    assert decisions[KITCHEN].scores == {LIVING: -39.6, KITCHEN: -21.7}


def test_the_default_confidence_weight_stays_inside_the_tie_margin():
    settings = Settings()
    assert settings.confidence_weight_db < settings.tie_margin_db

    # A full swing in confidence still leaves a 3.1 dB level lead as a clear win.
    arbiter = make()
    arbiter.presence(LIVING, True, 0.0)
    arbiter.detection(heard(LIVING, -28.1, confidence=1.0, cutoff=0.80), 1.0)
    decisions = by_camera(arbiter.detection(heard(KITCHEN, -23.0, confidence=0.80, cutoff=0.80), 1.0))

    assert decisions[KITCHEN].grant is True
    assert decisions[KITCHEN].tie_break is None


def test_the_confidence_weight_is_configurable():
    arbiter = make(settings=Settings(tie_margin_db=0.0, confidence_weight_db=0.0))
    arbiter.detection(heard(LIVING, -25.0, confidence=0.97, cutoff=0.97), 0.0)

    assert granted(arbiter.detection(heard(KITCHEN, -27.0, confidence=1.0, cutoff=0.97), 0.0)) == [LIVING]


# --- configuration and safety ------------------------------------------------


def test_the_window_length_is_configurable():
    arbiter = make(settings=Settings(window_s=0.6))
    arbiter.detection(heard(LIVING, -25.0), 0.0)

    assert arbiter.tick(0.5) == []
    assert granted(arbiter.tick(0.6)) == [LIVING]


def test_an_unknown_camera_is_never_silenced():
    arbiter = make()

    (decision,) = arbiter.detection(heard("garage", -40.0), 0.0)

    assert (decision.grant, decision.reason) == (True, REASON_UNCONFIGURED)
    assert arbiter.next_deadline() is None


def test_duplicate_camera_ids_are_rejected():
    with pytest.raises(ValueError):
        Arbiter([CameraConfig(LIVING), CameraConfig(LIVING)])


def test_unknown_states_and_cameras_are_ignored():
    arbiter = make()

    assert arbiter.state(LIVING, "timer_ringing", 0.0) == []
    assert arbiter.state("garage", STATE_SPEAKING, 0.0) == []
    arbiter.presence("garage", True, 0.0)

    assert arbiter.is_busy(LIVING, 0.0) is False
    assert arbiter.is_present("garage", 0.0) is False


# --- an evening in an open-plan room -----------------------------------------


def test_two_wake_words_end_to_end_with_stream_skew():
    """The kitchen stream runs 180 ms behind the living room stream."""
    arbiter = make()

    # Someone at the kitchen counter: the kitchen hears them best but reports later.
    arbiter.detection(heard(LIVING, -34.0, confidence=0.982, cutoff=0.97), 100.00)
    decisions = by_camera(arbiter.detection(heard(KITCHEN, -23.0, confidence=0.995, cutoff=0.97), 100.18))
    assert granted(decisions.values()) == [KITCHEN]
    assert decisions[LIVING].spread_s == pytest.approx(0.18)

    arbiter.state(KITCHEN, STATE_LISTENING, 100.20)
    arbiter.state(KITCHEN, STATE_THINKING, 103.00)
    arbiter.state(KITCHEN, STATE_SPEAKING, 104.50)

    # The living room camera hears the kitchen's reply and thinks it heard the wake word.
    (echo,) = arbiter.detection(heard(LIVING, -30.0), 106.00)
    assert echo.reason == REASON_BUSY

    arbiter.state(KITCHEN, STATE_IDLE, 108.00)

    # The reply's tail is still coming out of the speaker and through the delayed streams.
    (tail,) = arbiter.detection(heard(KITCHEN, -28.0), 110.50)
    assert tail.reason == REASON_BUSY

    # Later, on the sofa: close call on level, and only the living room camera sees them.
    arbiter.presence(LIVING, True, 138.00)
    arbiter.detection(heard(LIVING, -27.0, confidence=0.99, cutoff=0.97), 140.00)
    decisions = by_camera(arbiter.detection(heard(KITCHEN, -26.0, confidence=0.99, cutoff=0.97), 140.21))
    assert granted(decisions.values()) == [LIVING]
    assert decisions[LIVING].tie_break == TIE_PRESENCE
