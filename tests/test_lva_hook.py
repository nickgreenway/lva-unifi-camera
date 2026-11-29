"""The hook is tested against a stand-in for LVA's satellite class.

The stand-in has the same method names and the same observable behaviour the
hook relies on. `./test-addon.sh` separately checks that the hook installs on
the real, pinned Linux Voice Assistant.
"""

import importlib
import logging
import struct
import sys
from collections import deque
from types import SimpleNamespace

import pytest

from ucv import lva_hook
from ucv.lva_hook import Hook, HookSettings


def pcm(amplitude, samples=1024):
    return struct.pack(f"<{samples}h", *[amplitude if index % 2 else -amplitude for index in range(samples)])


class FakeLink:
    def __init__(self, up=True):
        self.up = up
        self.sent = []

    def send(self, message):
        if self.up:
            self.sent.append(dict(message))
        return self.up

    def of_type(self, kind):
        return [message for message in self.sent if message["type"] == kind]


class FakeTimer:
    created = []

    def __init__(self, interval, function, args):
        self.interval, self.function, self.args = interval, function, args
        self.started = self.cancelled = False
        FakeTimer.created.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.function(*self.args)


# 2026-11-29 17:02:27.500 UTC, as a wall-clock timestamp.
WALL_START = 1795971747.5


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def fake_lva():
    """A fresh module-like object whose satellite class behaves like LVA's where it matters."""

    class VoiceSatelliteProtocol:
        def __init__(self):
            self.state = SimpleNamespace(muted=False, satellite=self)
            self._pipeline_active = False
            self._is_streaming_audio = False
            self._continue_conversation = False
            self.calls = []

        def wakeup(self, wake_word):
            self.calls.append(("wakeup", wake_word.wake_word))
            self._pipeline_active = True
            self._emit("wake_word_detected")
            self._is_streaming_audio = True
            self._emit("listening")

        def handle_audio(self, audio_chunk, audio_chunk_2=None):
            self.calls.append(("live-audio", audio_chunk))

        def _emit(self, event, data=None):
            self.calls.append(("emit", event))

        def handle_voice_event(self, event_type, data):
            self.calls.append(("voice-event", event_type))
            return "handled"

        def _tts_finished(self):
            self._pipeline_active = False
            self._emit("tts_finished")
            self._emit("idle")

        def send_messages(self, messages):
            self.calls.append(("send", list(messages)))

    return SimpleNamespace(
        VoiceSatelliteProtocol=VoiceSatelliteProtocol,
        VoiceAssistantAudio=lambda data: ("audio", data),
        VoiceAssistantRequest=lambda start: ("request", start),
    )


def wake_word(probabilities=(0.9, 0.95, 1.0), cutoff=0.8, phrase="Hey Jarvis"):
    # sliding_window_size and stride as microWakeWord's hey_jarvis model has them.
    return SimpleNamespace(wake_word=phrase, probability_cutoff=cutoff, _probabilities=deque(probabilities), sliding_window_size=5, stride=3)


def block(label):
    """One 64 ms audio block (LVA's block size) that can be told apart from the others."""
    return bytes([label]) * 2048


@pytest.fixture(autouse=True)
def fresh_timers():
    FakeTimer.created = []


def installed(link=None, **settings):
    values = {"camera_id": "camera_2", "camera_name": "Kitchen", "out_sink": "ucv_camera_2_out"}
    values.update(settings)
    module = fake_lva()
    clock = Clock()
    hook = Hook(HookSettings(**values), link=link, clock=clock, timer_factory=FakeTimer, background=False, wall_clock=lambda: WALL_START + (clock.now - 1000.0))
    assert hook.install(module) is True
    return hook, module.VoiceSatelliteProtocol(), clock


def calls(satellite, kind):
    return [call[1] for call in satellite.calls if call[0] == kind]


# --- installation ------------------------------------------------------------


def test_an_unexpected_lva_is_left_untouched(caplog):
    module = fake_lva()
    del module.VoiceSatelliteProtocol._tts_finished
    original = module.VoiceSatelliteProtocol.wakeup

    with caplog.at_level(logging.WARNING):
        assert Hook(HookSettings(camera_id="camera_2"), link=FakeLink(), background=False).install(module) is False

    assert module.VoiceSatelliteProtocol.wakeup is original
    assert "not supported" in caplog.text and "_tts_finished" in caplog.text


def test_a_module_without_the_satellite_class_is_left_untouched():
    assert Hook(HookSettings(camera_id="camera_2")).install(SimpleNamespace()) is False


def test_install_reports_what_is_active(capsys):
    installed(link=FakeLink(), listening_timeout_s=15)
    assert "Camera hook active for camera_2 (Kitchen): arbitration on, listening watchdog 15 s, pre-roll 0 ms, replies play on ucv_camera_2_out." in capsys.readouterr().out

    installed(link=None)
    assert "arbitration off, listening watchdog off" in capsys.readouterr().out


# --- wake word: arbitration off ----------------------------------------------


def test_without_arbitration_a_wake_word_wakes_at_once():
    hook, satellite, _ = installed(link=None)

    satellite.wakeup(wake_word())

    assert calls(satellite, "wakeup") == ["Hey Jarvis"]
    assert FakeTimer.created == []


# --- wake word: arbitration on -----------------------------------------------


def test_a_wake_word_is_reported_and_held_until_decided():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    for _ in range(20):
        satellite.handle_audio(pcm(3277))  # about -20 dBFS

    satellite.wakeup(wake_word(probabilities=(0.9, 0.95, 1.0), cutoff=0.8))

    assert calls(satellite, "wakeup") == []
    (detection,) = link.of_type("detection")
    assert detection["camera"] == "camera_2"
    assert detection["phrase"] == "Hey Jarvis"
    assert detection["confidence"] == pytest.approx(0.95)
    assert detection["cutoff"] == 0.8
    assert detection["rms_dbfs"] == pytest.approx(-20.0, abs=0.1)
    (timer,) = FakeTimer.created
    assert timer.started and timer.interval == 0.75


def test_louder_speech_reports_a_higher_level():
    levels = []
    for amplitude in (328, 3277):
        link = FakeLink()
        hook, satellite, _ = installed(link=link)
        for _ in range(20):
            satellite.handle_audio(pcm(amplitude))
        satellite.wakeup(wake_word())
        levels.append(link.of_type("detection")[0]["rms_dbfs"])

    assert levels[1] - levels[0] == pytest.approx(20.0, abs=0.2)


def test_a_wake_word_engine_without_probabilities_reports_none():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)

    satellite.wakeup(SimpleNamespace(wake_word="Hey Jarvis"))

    (detection,) = link.of_type("detection")
    assert detection["confidence"] is None and detection["cutoff"] is None


def test_the_winner_wakes_and_sends_the_audio_it_held_first():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    satellite.wakeup(wake_word())
    satellite.handle_audio(b"turn ")
    satellite.handle_audio(b"on the ")
    seq = link.of_type("detection")[0]["seq"]

    hook.on_decision({"type": "decision", "seq": seq, "grant": True, "reason": "won", "winner": "camera_2"})
    satellite.handle_audio(b"TV")

    assert calls(satellite, "wakeup") == ["Hey Jarvis"]
    assert calls(satellite, "send") == [[("audio", b"turn "), ("audio", b"on the ")]]
    assert FakeTimer.created[0].cancelled

    order = [call for call in satellite.calls if call[0] in ("wakeup", "send") or call == ("live-audio", b"TV")]
    assert [kind for kind, _ in order] == ["wakeup", "send", "live-audio"]


def test_the_loser_stays_quiet(caplog):
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    satellite.wakeup(wake_word())
    satellite.handle_audio(b"turn on the TV")
    seq = link.of_type("detection")[0]["seq"]

    with caplog.at_level(logging.INFO):
        hook.on_decision({"type": "decision", "seq": seq, "grant": False, "reason": "lost", "winner": "camera_1"})

    assert calls(satellite, "wakeup") == []
    assert calls(satellite, "send") == []
    assert link.of_type("state") == []
    assert "Wake word ignored on camera_2 (Kitchen): lost, camera_1 answers" in caplog.text

    # Nothing is left pending: later audio is not hoarded and a late timer does nothing.
    FakeTimer.created[0].fire()
    assert calls(satellite, "wakeup") == []


def test_each_detection_gets_its_own_sequence_number():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)

    satellite.wakeup(wake_word())
    satellite.wakeup(wake_word())

    first, second = link.of_type("detection")
    assert second["seq"] == first["seq"] + 1


# --- the first word of the command ---------------------------------------------


def said(satellite):
    """The labels of the audio blocks sent ahead of the live stream."""
    return [chunk[0] for batch in calls(satellite, "send") for kind, chunk in batch if kind == "audio"]


def said_ms(satellite):
    """How much audio was sent ahead of the live stream, per block, in ms."""
    return [len(chunk) / 32 for batch in calls(satellite, "send") for kind, chunk in batch if kind == "audio"]


def test_audio_from_the_end_of_the_wake_word_is_sent_first():
    """The detector fires 150 ms after the wake word; the start of the command is in that gap."""
    link = FakeLink()
    hook, satellite, _ = installed(link=link, preroll_ms=400)
    for label in range(1, 11):  # 640 ms: "...Jarvis, turn" - the last 150 ms are the command
        satellite.handle_audio(block(label))

    satellite.wakeup(wake_word())
    satellite.handle_audio(block(11))  # still deciding
    hook.on_decision({"type": "decision", "seq": link.of_type("detection")[0]["seq"], "grant": True})
    satellite.handle_audio(block(12))

    # Exactly the 150 ms since the wake word ended (the end of block 8, then 9 and 10),
    # then what arrived while deciding. Nothing of the wake word itself.
    assert said(satellite) == [8, 9, 10, 11]
    assert said_ms(satellite) == [22, 64, 64, 64]
    order = [call for call in satellite.calls if call[0] in ("wakeup", "send") or call == ("live-audio", block(12))]
    assert [kind for kind, _ in order] == ["wakeup", "send", "live-audio"]


def test_the_tail_of_the_wake_word_is_never_sent():
    """Sending it made Home Assistant hear "...vis", then a pause, and end the request."""
    hook, satellite, _ = installed(link=None, preroll_ms=1500)
    for label in range(1, 30):
        satellite.handle_audio(block(label))

    satellite.wakeup(wake_word())

    assert sum(said_ms(satellite)) == 150


def test_the_setting_can_only_shorten_what_is_sent():
    hook, satellite, _ = installed(link=None, preroll_ms=64)
    for label in range(1, 6):
        satellite.handle_audio(block(label))

    satellite.wakeup(wake_word())

    assert said(satellite) == [5]
    assert said_ms(satellite) == [64]


def test_an_engine_that_does_not_report_its_timing_gets_no_earlier_audio():
    hook, satellite, _ = installed(link=None, preroll_ms=400)
    satellite.handle_audio(block(1))

    satellite.wakeup(SimpleNamespace(wake_word="Hey Jarvis"))

    assert said(satellite) == []


def test_without_arbitration_the_earlier_audio_is_still_sent():
    hook, satellite, _ = installed(link=None, preroll_ms=128)
    for label in range(1, 6):
        satellite.handle_audio(block(label))

    satellite.wakeup(wake_word())

    assert calls(satellite, "wakeup") == ["Hey Jarvis"]
    assert said(satellite) == [4, 5]
    assert said_ms(satellite) == [64, 64]


@pytest.mark.parametrize("failure", ["timeout", "unreachable", "link_lost"])
def test_failing_open_keeps_the_earlier_audio(failure):
    link = FakeLink(up=failure != "unreachable")
    hook, satellite, _ = installed(link=link, preroll_ms=64)
    satellite.handle_audio(block(1))
    satellite.handle_audio(block(2))

    satellite.wakeup(wake_word())
    if failure == "timeout":
        FakeTimer.created[0].fire()
    elif failure == "link_lost":
        hook.on_link_lost()

    assert calls(satellite, "wakeup") == ["Hey Jarvis"]
    assert said(satellite) == [2]


def test_with_pre_roll_off_only_the_audio_heard_while_deciding_is_sent():
    link = FakeLink()
    hook, satellite, _ = installed(link=link, preroll_ms=0)
    satellite.handle_audio(block(1))
    satellite.wakeup(wake_word())
    satellite.handle_audio(block(2))

    hook.on_decision({"type": "decision", "seq": link.of_type("detection")[0]["seq"], "grant": True})

    assert said(satellite) == [2]


def test_the_rolling_buffer_keeps_only_recent_audio():
    hook, satellite, _ = installed(link=None, preroll_ms=1500)
    for label in range(1, 101):  # 6.4 s
        satellite.handle_audio(block(label))

    assert 1500 <= len(hook._recent) * 64 < 1500 + 64
    assert hook._recent[-1] == block(100)
    assert sum(len(chunk) for chunk in hook._recent_audio(1500)) == 1500 * 32


def test_nothing_is_injected_into_a_stream_that_is_already_open():
    hook, satellite, _ = installed(link=None, preroll_ms=200)
    satellite.handle_audio(block(1))
    satellite._is_streaming_audio = True  # a follow-up turn is being streamed

    satellite.wakeup(wake_word())

    assert said(satellite) == []


def test_a_muted_assistant_sends_nothing():
    hook, satellite, _ = installed(link=FakeLink(), preroll_ms=200)
    satellite.handle_audio(block(1))
    satellite.state.muted = True

    satellite.wakeup(wake_word())

    assert said(satellite) == []


def test_each_run_logs_its_timings(caplog):
    link = FakeLink()
    hook, satellite, clock = installed(link=link, preroll_ms=400)
    for label in range(1, 11):
        satellite.handle_audio(block(label))

    satellite.wakeup(wake_word())
    clock.now += 0.064
    satellite.handle_audio(block(11))
    clock.now += 0.020
    with caplog.at_level(logging.INFO):
        hook.on_decision({"type": "decision", "seq": link.of_type("detection")[0]["seq"], "grant": True})

    (line,) = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Run on")]
    # The model averages 5 outputs 30 ms apart, so it fires at least 150 ms after the wake word.
    assert "Run on camera_2 (Kitchen): wake word ended about " in line
    assert line.endswith("pre-roll starts 0 ms after wake word end, sent 214 ms of earlier audio first (150 ms from before the detection, 64 ms while deciding).")
    times = [part.split()[-1] for part in line.split(",")[:3]]
    ended, detected, started = [float(value[-6:]) for value in times]
    assert detected - ended == pytest.approx(0.150, abs=0.002)
    assert started - detected == pytest.approx(0.084, abs=0.002)


def test_a_run_without_earlier_audio_says_so(caplog):
    hook, satellite, _ = installed(link=None, preroll_ms=0)

    with caplog.at_level(logging.INFO):
        satellite.wakeup(SimpleNamespace(wake_word="Hey Jarvis"))

    (line,) = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Run on")]
    assert "wake word ended about" not in line  # this engine does not expose its timing
    assert "pre-roll starts at the detection" in line
    assert "sent 0 ms of earlier audio first" in line


# --- wake word: failing open -------------------------------------------------


def test_no_answer_in_time_wakes_anyway(caplog):
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    satellite.wakeup(wake_word())

    with caplog.at_level(logging.WARNING):
        FakeTimer.created[0].fire()

    assert calls(satellite, "wakeup") == ["Hey Jarvis"]
    assert "waking without arbitration" in caplog.text

    # The answer turning up afterwards must not wake it a second time.
    hook.on_decision({"type": "decision", "seq": link.of_type("detection")[0]["seq"], "grant": True})
    assert calls(satellite, "wakeup") == ["Hey Jarvis"]


def test_an_unreachable_service_wakes_at_once():
    hook, satellite, _ = installed(link=FakeLink(up=False))

    satellite.wakeup(wake_word())

    assert calls(satellite, "wakeup") == ["Hey Jarvis"]
    assert FakeTimer.created == []


def test_losing_the_service_while_waiting_wakes():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    satellite.wakeup(wake_word())

    hook.on_link_lost()

    assert calls(satellite, "wakeup") == ["Hey Jarvis"]
    assert FakeTimer.created[0].cancelled


def test_a_bug_in_the_hook_falls_back_to_stock_behaviour(caplog):
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    link.send = lambda message: 1 / 0

    with caplog.at_level(logging.ERROR):
        satellite.wakeup(wake_word())

    assert calls(satellite, "wakeup") == ["Hey Jarvis"]
    assert "waking as stock LVA" in caplog.text


def test_audio_keeps_flowing_if_measuring_it_fails():
    hook, satellite, _ = installed(link=FakeLink())
    hook._energy.add = lambda chunk: 1 / 0

    satellite.handle_audio(b"audio")

    assert calls(satellite, "live-audio") == [b"audio"]


# --- cases stock LVA already ignores -------------------------------------------


@pytest.mark.parametrize("condition", ["muted", "pipeline_active"])
def test_muted_or_busy_assistants_are_not_arbitrated(condition):
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    if condition == "muted":
        satellite.state.muted = True
    else:
        satellite._pipeline_active = True

    satellite.wakeup(wake_word())

    assert link.of_type("detection") == []
    assert calls(satellite, "wakeup") == ["Hey Jarvis"]  # passed through; real LVA returns early here


def test_a_grant_for_a_session_that_has_gone_is_dropped():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    satellite.wakeup(wake_word())
    satellite.state.satellite = object()  # Home Assistant reconnected: a new session object

    hook.on_decision({"type": "decision", "seq": link.of_type("detection")[0]["seq"], "grant": True})

    assert calls(satellite, "wakeup") == []


# --- conversation state ------------------------------------------------------


def test_states_are_reported_so_other_cameras_stay_quiet():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)

    for event in ("wake_word_detected", "listening", "stt_text", "thinking", "tts_text", "tts_speaking", "tts_finished", "listening", "idle"):
        satellite._emit(event)

    assert [message["state"] for message in link.of_type("state")] == ["listening", "listening", "thinking", "speaking", "listening", "idle"]
    assert {message["camera"] for message in link.of_type("state")} == {"camera_2"}
    # LVA still received every event itself.
    assert len(calls(satellite, "emit")) == 9


def test_enum_events_muting_and_disconnects_are_understood():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)

    satellite._emit(SimpleNamespace(value="tts_speaking"))
    satellite._emit("muted", {"muted": True})
    satellite._emit("muted", {"muted": False})
    satellite._emit("disconnected")

    assert [message["state"] for message in link.of_type("state")] == ["speaking", "idle", "idle"]


def test_a_granted_wake_reports_listening_through_lvas_own_events():
    link = FakeLink()
    hook, satellite, _ = installed(link=link)
    satellite.wakeup(wake_word())

    hook.on_decision({"type": "decision", "seq": link.of_type("detection")[0]["seq"], "grant": True})

    assert [message["state"] for message in link.of_type("state")] == ["listening", "listening"]


# --- playback log ------------------------------------------------------------


def test_every_playback_is_logged_with_its_camera_and_sink(caplog):
    hook, satellite, _ = installed(link=None)

    with caplog.at_level(logging.INFO):
        satellite._emit("wake_word_detected")
        satellite._emit("tts_speaking")
        satellite._emit("timer_ringing")
        satellite._emit("thinking")

    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Playback")]
    assert lines == [
        "Playback on camera_2 (Kitchen): wake chime -> ucv_camera_2_out",
        "Playback on camera_2 (Kitchen): spoken reply -> ucv_camera_2_out",
        "Playback on camera_2 (Kitchen): timer alarm -> ucv_camera_2_out",
    ]


# --- listening watchdog ------------------------------------------------------


def test_a_stuck_listener_is_reset(caplog):
    link = FakeLink()
    hook, satellite, clock = installed(link=link, listening_timeout_s=15)
    satellite.wakeup(wake_word())
    hook.on_decision({"type": "decision", "seq": link.of_type("detection")[0]["seq"], "grant": True})

    clock.now += 15.0
    assert hook.check_watchdog() is False

    clock.now += 0.5
    with caplog.at_level(logging.WARNING):
        assert hook.check_watchdog() is True

    assert satellite._is_streaming_audio is False
    assert satellite._pipeline_active is False
    assert ("request", False) in calls(satellite, "send")[-1]
    assert link.of_type("state")[-1]["state"] == "idle"
    assert "listening for 16 s with no progress" in caplog.text

    # Reset once, not on every later check.
    clock.now += 60
    assert hook.check_watchdog() is False


def test_progress_from_home_assistant_restarts_the_watchdog():
    hook, satellite, clock = installed(link=None, listening_timeout_s=15)
    satellite._emit("listening")

    clock.now += 10
    assert satellite.handle_voice_event("STT_VAD_START", {}) == "handled"
    clock.now += 10
    assert hook.check_watchdog() is False

    clock.now += 6
    assert hook.check_watchdog() is True


def test_leaving_listening_disarms_the_watchdog():
    hook, satellite, clock = installed(link=None, listening_timeout_s=15)
    satellite._emit("listening")
    satellite._emit("thinking")

    clock.now += 600

    assert hook.check_watchdog() is False


def test_a_follow_up_turn_rearms_the_watchdog():
    hook, satellite, clock = installed(link=None, listening_timeout_s=15)
    satellite._emit("listening")
    satellite._emit("tts_speaking")
    clock.now += 100
    satellite._emit("listening")  # reply finished, the mic reopened

    clock.now += 14
    assert hook.check_watchdog() is False
    clock.now += 2
    assert hook.check_watchdog() is True


def test_the_watchdog_can_be_switched_off():
    hook, satellite, clock = installed(link=None, listening_timeout_s=0)
    satellite._emit("listening")

    clock.now += 3600

    assert hook.check_watchdog() is False


# --- settings and arming -----------------------------------------------------


def test_settings_come_from_the_environment():
    settings = HookSettings.from_env(
        {
            "UCV_CAMERA_ID": "camera_2",
            "UCV_CAMERA_NAME": "Kitchen",
            "UCV_OUT_SINK": "ucv_camera_2_out",
            "UCV_ARBITER_SOCKET": "/run/ucv/arbiter.sock",
            "UCV_ENERGY_WINDOW_MS": "800",
            "UCV_DECISION_TIMEOUT_MS": "900",
            "UCV_LISTENING_TIMEOUT_S": "20",
            "UCV_PREROLL_MS": "400",
        }
    )

    assert settings == HookSettings("camera_2", "Kitchen", "ucv_camera_2_out", "/run/ucv/arbiter.sock", 800, 0.9, 20.0, 400)


def test_missing_or_bad_settings_fall_back_to_safe_defaults():
    settings = HookSettings.from_env({"UCV_CAMERA_ID": "camera_1", "UCV_ARBITER_SOCKET": "", "UCV_LISTENING_TIMEOUT_S": "soon"})

    assert settings.arbiter_socket is None
    assert settings.listening_timeout_s == 0
    assert settings.decision_timeout_s == 0.75
    assert settings.preroll_ms == 0
    assert settings.label == "camera_1"
    # Pre-roll cannot ask for more than the rolling buffer holds.
    assert HookSettings.from_env({"UCV_CAMERA_ID": "camera_1", "UCV_PREROLL_MS": "9000"}).preroll_ms == 1500


def test_arming_does_nothing_without_a_camera_id():
    before = list(sys.meta_path)

    assert lva_hook.arm({}) is None
    assert sys.meta_path == before


def test_arming_installs_the_hook_when_lva_imports_its_satellite_module(tmp_path, monkeypatch):
    package = tmp_path / "linux_voice_assistant"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "satellite.py").write_text(
        "class VoiceSatelliteProtocol:\n"
        + "".join(f"    def {name}(self, *args, **kwargs):\n        return '{name}'\n" for name in lva_hook.REQUIRED_METHODS)
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    for name in ("linux_voice_assistant", "linux_voice_assistant.satellite"):
        monkeypatch.delitem(sys.modules, name, raising=False)

    hook = lva_hook.arm({"UCV_CAMERA_ID": "camera_1"})
    module = importlib.import_module("linux_voice_assistant.satellite")

    assert hook is not None
    assert module.VoiceSatelliteProtocol.wakeup.__qualname__.startswith("Hook.install")
    assert module.VoiceSatelliteProtocol._tts_finished(None) == "_tts_finished"  # not wrapped
    # With arbitration off the wrapped wake-up still reaches LVA's own.
    assert module.VoiceSatelliteProtocol().wakeup("wake word") is None
    assert not any(isinstance(finder, lva_hook._InstallOnImport) for finder in sys.meta_path)

    for name in ("linux_voice_assistant", "linux_voice_assistant.satellite"):
        sys.modules.pop(name, None)
