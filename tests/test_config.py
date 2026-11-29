import pytest

from ucv.config import ConfigError, credentials_document, load, runtime_document, slot_keys

SHARED = {
    "protect_controller": "PROTECT_CONTROLLER",
    "protect_username": "LOCAL_USERNAME",
    "protect_password": "LOCAL_PASSWORD",
    "verify_tls": False,
    "mic_rate": 16000,
    "debug_logging": False,
}

SINGLE = {
    **SHARED,
    "rtsp_url": "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_1?enableSrtp",
    "protect_camera": "Camera Name 1",
    "client_name": "unifi-camera-satellite",
}


def slot(number, **fields):
    """Options for one camera slot, filled with placeholders unless overridden."""
    keys = slot_keys(number)
    values = {
        "rtsp_url": f"rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_{number}?enableSrtp",
        "protect_camera": f"Camera Name {number}",
    }
    values.update(fields)
    return {keys[field]: value for field, value in values.items()}


def two_cameras(**extra):
    return {**SINGLE, **slot(2), **extra}


def error(options):
    with pytest.raises(ConfigError) as caught:
        load(options)
    return str(caught.value)


# --- the option keys ---------------------------------------------------------


def test_slot_one_is_the_original_single_camera_keys():
    assert slot_keys(1)["rtsp_url"] == "rtsp_url"
    assert slot_keys(1)["protect_camera"] == "protect_camera"
    assert slot_keys(1)["name"] == "client_name"
    assert slot_keys(1)["gain_offset_db"] == "camera_1_gain_offset_db"


def test_other_slots_are_numbered_fields():
    assert slot_keys(3) == {
        "rtsp_url": "camera_3_rtsp_url",
        "protect_camera": "camera_3_protect_camera",
        "name": "camera_3_name",
        "group": "camera_3_group",
        "gain_offset_db": "camera_3_gain_offset_db",
    }


# --- one camera --------------------------------------------------------------


def test_one_camera_keeps_the_historical_names():
    config = load(SINGLE)

    assert config.legacy is True
    (only,) = config.cameras
    assert (only.slot, only.id) == (1, "camera_1")
    assert only.name == "unifi-camera-satellite"
    assert only.mic_source == "camera_mic"
    assert only.out_sink == "lva_out"
    assert only.protect_camera == "Camera Name 1"
    assert config.arbitration.enabled is False


def test_empty_fields_for_the_other_slots_change_nothing():
    blank = {"camera_2_rtsp_url": "", "camera_2_protect_camera": "", "camera_2_name": "  "}

    assert load({**SINGLE, **blank}) == load(SINGLE)


def test_one_camera_name_falls_back_to_the_default():
    assert load({**SINGLE, "client_name": ""}).cameras[0].name == "unifi-camera-satellite"


@pytest.mark.parametrize(
    "key, fragment",
    [
        ("rtsp_url", "Camera 1: the RTSP(S) URL is required"),
        ("protect_camera", "Camera 1: the Protect camera name is required"),
        ("protect_controller", "Protect controller is required"),
        ("protect_username", "Protect username is required"),
        ("protect_password", "Protect password is required"),
    ],
)
def test_missing_required_values_are_named(key, fragment):
    assert fragment in error({**SINGLE, key: ""})


def test_nothing_configured_says_where_to_start():
    assert "No camera is configured" in error({**SHARED, "rtsp_url": "", "protect_camera": ""})
    assert "No camera is configured" in error(SHARED)


def test_a_malformed_rtsp_url_is_rejected_without_echoing_it():
    message = error({**SINGLE, "rtsp_url": "http://user:hunter2@example.invalid/stream"})

    assert "must begin with rtsp://" in message
    assert "hunter2" not in message


@pytest.mark.parametrize("rate", [7999, 48001, "16000", True, 16000.5])
def test_mic_rate_out_of_range_or_wrong_type(rate):
    assert "sample rate" in error({**SINGLE, "mic_rate": rate})


# --- several cameras ---------------------------------------------------------


def test_two_cameras_get_distinct_audio_devices():
    config = load(two_cameras())

    assert config.legacy is False
    first, second = config.cameras
    assert (first.slot, first.id, second.slot, second.id) == (1, "camera_1", 2, "camera_2")
    assert (first.mic_source, first.out_sink) == ("ucv_camera_1_mic", "ucv_camera_1_out")
    assert (second.mic_source, second.out_sink) == ("ucv_camera_2_mic", "ucv_camera_2_out")
    assert (second.group, second.gain_offset_db) == ("default", 0.0)


def test_surrounding_whitespace_from_pasting_is_ignored():
    config = load({**SINGLE, **slot(2, rtsp_url="  rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_2?enableSrtp\n", protect_camera=" Camera Name 2 ")})

    assert config.cameras[1].rtsp_url == "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_2?enableSrtp"
    assert config.cameras[1].protect_camera == "Camera Name 2"


def test_satellites_are_named_after_the_protect_camera_unless_named():
    config = load(two_cameras())
    assert [camera.name for camera in config.cameras] == ["Camera Name 1", "Camera Name 2"]

    config = load({**SINGLE, "client_name": "Living Room", **slot(2, name="Kitchen")})
    assert [camera.name for camera in config.cameras] == ["Living Room", "Kitchen"]


def test_slots_can_be_skipped():
    config = load({**SHARED, **slot(2), **slot(4)})

    assert config.legacy is False
    assert [camera.slot for camera in config.cameras] == [2, 4]
    assert config.cameras[0].mic_source == "ucv_camera_2_mic"


def test_a_lone_camera_outside_slot_one_is_not_the_single_camera_layout():
    config = load({**SHARED, **slot(2)})

    assert config.legacy is False
    assert config.cameras[0].mic_source == "ucv_camera_2_mic"
    assert config.arbitration.enabled is False


def test_all_four_slots():
    config = load({**SINGLE, **slot(2), **slot(3), **slot(4)})

    assert [camera.id for camera in config.cameras] == ["camera_1", "camera_2", "camera_3", "camera_4"]


def test_no_camera_audio_device_name_contains_another():
    # Linux Voice Assistant's audio library falls back to substring matching.
    config = load({**SINGLE, **slot(2), **slot(3), **slot(4)})
    names = [name for camera in config.cameras for name in (camera.mic_source, camera.out_sink)]

    for name in names:
        assert not [other for other in names if other != name and name in other]


@pytest.mark.parametrize(
    "fields, fragment",
    [
        ({"rtsp_url": ""}, "Camera 2: the RTSP(S) URL is required"),
        ({"protect_camera": ""}, "Camera 2: the Protect camera name is required"),
        ({"rtsp_url": "rtsp//PROTECT_CONTROLLER/SECRET_STREAM"}, "Camera 2: the RTSP(S) URL must begin with"),
    ],
)
def test_a_half_filled_or_malformed_slot_is_named(fields, fragment):
    message = error({**SINGLE, **slot(2, **fields)})

    assert fragment in message
    assert "SECRET_STREAM" not in message


def test_pasting_the_same_camera_twice_is_caught():
    same_url = error({**SINGLE, **slot(2, rtsp_url=SINGLE["rtsp_url"])})
    assert "Camera 2: it has the same RTSP(S) URL as camera 1" in same_url
    assert "STREAM_ID" not in same_url

    assert "same Protect camera name as camera 1" in error({**SINGLE, **slot(2, protect_camera="camera name 1")})
    assert "Home Assistant name is already used by camera 1" in error({**SINGLE, "client_name": "Hall", **slot(2, name="hall")})


def test_groups_and_gain_offsets_per_slot():
    config = load({**SINGLE, "camera_1_gain_offset_db": -1.5, **slot(2, group="upstairs", gain_offset_db=2)})

    assert (config.cameras[0].group, config.cameras[0].gain_offset_db) == ("default", -1.5)
    assert (config.cameras[1].group, config.cameras[1].gain_offset_db) == ("upstairs", 2.0)


@pytest.mark.parametrize("offset", [-24.1, 24.1, "3", True])
def test_gain_offset_is_bounded(offset):
    assert "Camera 2: the gain offset" in error({**SINGLE, **slot(2, gain_offset_db=offset)})


# --- arbitration settings ----------------------------------------------------


def test_arbitration_defaults_on_when_cameras_share_a_group():
    arbitration = load(two_cameras()).arbitration

    assert arbitration.enabled is True
    assert arbitration.window_ms == 250
    assert arbitration.tie_margin_db == 3.0
    assert arbitration.confidence_weight_db == 2.0
    assert arbitration.energy_window_ms == 1000
    assert arbitration.echo_tail_ms == 3000
    assert arbitration.presence == "protect"
    assert arbitration.presence_hold_s == 10
    assert arbitration.log_decisions is True


def test_arbitration_is_off_when_no_two_cameras_share_a_group():
    assert load(SINGLE).arbitration.enabled is False
    assert load({**SINGLE, **slot(2, group="upstairs")}).arbitration.enabled is False
    # Asking for it cannot switch it on when there is nothing to arbitrate.
    assert load({**SINGLE, "arbitration_enabled": True}).arbitration.enabled is False


def test_arbitration_can_be_switched_off_and_tuned():
    arbitration = load(
        two_cameras(
            arbitration_enabled=False,
            arbitration_window_ms=400,
            arbitration_tie_margin_db=1.5,
            arbitration_presence="none",
            arbitration_log_decisions=False,
        )
    ).arbitration

    assert arbitration.enabled is False
    assert arbitration.window_ms == 400
    assert arbitration.tie_margin_db == 1.5
    assert arbitration.presence == "none"
    assert arbitration.log_decisions is False


@pytest.mark.parametrize(
    "settings, fragment",
    [
        ({"arbitration_window_ms": 10}, "'arbitration_window_ms' must be between 50 and 2000"),
        ({"arbitration_window_ms": 250.5}, "'arbitration_window_ms' must be a whole number"),
        ({"arbitration_tie_margin_db": -1}, "'arbitration_tie_margin_db' must be between 0 and 12"),
        ({"arbitration_echo_tail_ms": "3000"}, "'arbitration_echo_tail_ms' must be a number"),
        ({"arbitration_presence": "motion"}, "'arbitration_presence' must be"),
        ({"arbitration_enabled": "yes"}, "'arbitration_enabled' must be true or false"),
        ({"arbitration_log_decisions": 1}, "'arbitration_log_decisions' must be true or false"),
    ],
)
def test_arbitration_settings_are_validated(settings, fragment):
    assert fragment in error(two_cameras(**settings))


# --- listening watchdog ------------------------------------------------------


def test_one_camera_stays_stock_unless_the_watchdog_is_asked_for():
    config = load(SINGLE)
    assert (config.listening_timeout_s, config.preroll_ms, config.hook_enabled) == (0, 0, False)

    config = load({**SINGLE, "preroll_ms": 300})
    assert (config.preroll_ms, config.hook_enabled) == (300, True)

    config = load({**SINGLE, "listening_timeout_s": 20})
    assert (config.listening_timeout_s, config.hook_enabled) == (20, True)


def test_several_cameras_get_the_watchdog_and_the_hook_by_default():
    config = load(two_cameras())
    assert (config.listening_timeout_s, config.preroll_ms, config.hook_enabled) == (15, 400, True)

    # Even with everything switched off the hook stays, for the playback log.
    config = load(two_cameras(listening_timeout_s=0, arbitration_enabled=False))
    assert (config.listening_timeout_s, config.hook_enabled) == (0, True)


@pytest.mark.parametrize("value", [-1, 301, 2.5, "15"])
def test_the_watchdog_timeout_is_validated(value):
    assert "'listening_timeout_s'" in error(two_cameras(listening_timeout_s=value))


@pytest.mark.parametrize("value", [-1, 1501, "400"])
def test_the_pre_roll_is_validated(value):
    assert "'preroll_ms'" in error(two_cameras(preroll_ms=value))


# --- output documents --------------------------------------------------------


def test_runtime_document_has_cameras_but_no_protect_login():
    document = runtime_document(load(two_cameras(wake_model="hey_jarvis")))

    assert [entry["id"] for entry in document["cameras"]] == ["camera_1", "camera_2"]
    assert [entry["slot"] for entry in document["cameras"]] == [1, 2]
    assert document["cameras"][1]["mic_source"] == "ucv_camera_2_mic"
    assert document["wake_model"] == "hey_jarvis"
    assert document["arbitration"]["window_ms"] == 250
    assert (document["listening_timeout_s"], document["preroll_ms"], document["hook"]) == (15, 400, True)
    assert "LOCAL_PASSWORD" not in repr(document)
    assert "LOCAL_USERNAME" not in repr(document)


def test_credentials_document_matches_what_the_speaker_bridge_reads():
    assert credentials_document(load({**SINGLE, "verify_tls": True})) == {
        "controller": "PROTECT_CONTROLLER",
        "username": "LOCAL_USERNAME",
        "password": "LOCAL_PASSWORD",
        "verifyTls": True,
    }
