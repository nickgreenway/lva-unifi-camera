import pytest

from ucv.config import ConfigError, credentials_document, load, runtime_document

SHARED = {
    "protect_controller": "PROTECT_CONTROLLER",
    "protect_username": "LOCAL_USERNAME",
    "protect_password": "LOCAL_PASSWORD",
    "verify_tls": False,
    "mic_rate": 16000,
    "debug_logging": False,
}

LEGACY = {
    **SHARED,
    "rtsp_url": "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID?enableSrtp",
    "protect_camera": "Camera Name",
    "client_name": "unifi-camera-satellite",
}


def camera(camera_id, **overrides):
    entry = {
        "id": camera_id,
        "name": f"{camera_id} camera",
        "rtsp_url": f"rtsps://PROTECT_CONTROLLER:7441/STREAM_{camera_id.upper()}?enableSrtp",
        "protect_camera": f"Protect {camera_id}",
    }
    entry.update(overrides)
    return entry


def multi(*cameras, **extra):
    return {**SHARED, "rtsp_url": "", "protect_camera": "", "cameras": list(cameras), **extra}


def error(options):
    with pytest.raises(ConfigError) as caught:
        load(options)
    return str(caught.value)


# --- legacy single camera ----------------------------------------------------


def test_legacy_options_keep_the_historical_names():
    config = load(LEGACY)

    assert config.legacy is True
    (only,) = config.cameras
    assert only.id == "default"
    assert only.name == "unifi-camera-satellite"
    assert only.mic_source == "camera_mic"
    assert only.out_sink == "lva_out"
    assert only.protect_camera == "Camera Name"
    assert config.arbitration.enabled is False


def test_legacy_options_with_the_new_keys_at_their_defaults():
    config = load({**LEGACY, "cameras": [], "arbitration": {}})

    assert config.legacy is True
    assert len(config.cameras) == 1


def test_legacy_client_name_falls_back_to_the_default():
    assert load({**LEGACY, "client_name": ""}).cameras[0].name == "unifi-camera-satellite"


@pytest.mark.parametrize(
    "key, fragment",
    [
        ("rtsp_url", "RTSP(S) URL is required"),
        ("protect_camera", "Protect camera name is required"),
        ("protect_controller", "Protect controller is required"),
        ("protect_username", "Protect username is required"),
        ("protect_password", "Protect password is required"),
    ],
)
def test_missing_required_values_are_named(key, fragment):
    assert fragment in error({**LEGACY, key: ""})


def test_a_malformed_rtsp_url_is_rejected_without_echoing_it():
    message = error({**LEGACY, "rtsp_url": "http://user:hunter2@example.invalid/stream"})

    assert "must begin with rtsp://" in message
    assert "hunter2" not in message


@pytest.mark.parametrize("rate", [7999, 48001, "16000", True, 16000.5])
def test_mic_rate_out_of_range_or_wrong_type(rate):
    assert "sample rate" in error({**LEGACY, "mic_rate": rate})


# --- several cameras ---------------------------------------------------------


def test_cameras_get_distinct_audio_devices_and_defaults():
    config = load(multi(camera("living_room"), camera("kitchen", gain_offset_db=2.5, group="downstairs")))

    assert config.legacy is False
    living, kitchen = config.cameras
    assert (living.mic_source, living.out_sink) == ("ucv_living_room_mic", "ucv_living_room_out")
    assert (kitchen.mic_source, kitchen.out_sink) == ("ucv_kitchen_mic", "ucv_kitchen_out")
    assert (living.group, living.gain_offset_db) == ("default", 0.0)
    assert (kitchen.group, kitchen.gain_offset_db) == ("downstairs", 2.5)


def test_no_camera_audio_device_name_contains_another():
    # Linux Voice Assistant's audio library falls back to substring matching.
    config = load(multi(camera("a"), camera("a_2"), camera("kitchen"), camera("kitchen_2")))
    names = [name for entry in config.cameras for name in (entry.mic_source, entry.out_sink)]

    for name in names:
        assert not [other for other in names if other != name and name in other]


def test_legacy_keys_and_a_camera_list_together_are_refused():
    message = error({**multi(camera("kitchen")), "rtsp_url": "rtsp://PROTECT_CONTROLLER:7447/STREAM_ID"})

    assert "'rtsp_url' is set at the top level" in message
    assert "STREAM_ID" not in message


def test_a_leftover_client_name_does_not_block_a_camera_list():
    config = load({**multi(camera("kitchen")), "client_name": "unifi-camera-satellite"})

    assert config.cameras[0].name == "kitchen camera"


@pytest.mark.parametrize("bad_id", ["", "Kitchen", "kitchen-1", "a" * 25, "kitchen 1"])
def test_camera_ids_must_be_simple_slugs(bad_id):
    assert "'id' must be" in error(multi(camera("ok"), camera(bad_id)))


def test_duplicates_are_refused():
    assert "id 'kitchen' is already used by camera 1" in error(multi(camera("kitchen"), camera("kitchen")))
    assert "same Protect camera" in error(multi(camera("a", protect_camera="Front"), camera("b", protect_camera="front")))
    assert "name is already used" in error(multi(camera("a", name="Hall"), camera("b", name="hall")))


@pytest.mark.parametrize("key", ["name", "rtsp_url", "protect_camera"])
def test_each_camera_needs_its_fields(key):
    message = error(multi(camera("kitchen", **{key: ""})))

    assert "Camera 'kitchen'" in message


def test_camera_errors_do_not_echo_the_stream_url():
    message = error(multi(camera("kitchen", rtsp_url="rtsp//PROTECT_CONTROLLER/SECRET_STREAM")))

    assert "Camera 'kitchen'" in message
    assert "SECRET_STREAM" not in message


def test_too_many_cameras():
    assert "At most 4 cameras" in error(multi(*[camera(f"cam{index}") for index in range(5)]))


def test_cameras_must_be_objects_in_a_list():
    assert "'cameras' must be a list" in error({**SHARED, "cameras": {"id": "kitchen"}})
    assert "each camera must be an object" in error(multi("kitchen"))


@pytest.mark.parametrize("offset", [-24.1, 24.1, "3", True])
def test_gain_offset_is_bounded(offset):
    assert "'gain_offset_db'" in error(multi(camera("kitchen", gain_offset_db=offset)))


# --- arbitration settings ----------------------------------------------------


def test_arbitration_defaults_on_when_cameras_share_a_group():
    arbitration = load(multi(camera("living_room"), camera("kitchen"))).arbitration

    assert arbitration.enabled is True
    assert arbitration.window_ms == 250
    assert arbitration.tie_margin_db == 3.0
    assert arbitration.confidence_weight_db == 6.0
    assert arbitration.energy_window_ms == 1000
    assert arbitration.echo_tail_ms == 3000
    assert arbitration.presence == "protect"
    assert arbitration.presence_hold_s == 10
    assert arbitration.log_decisions is True


def test_arbitration_is_off_when_no_two_cameras_share_a_group():
    assert load(multi(camera("kitchen"))).arbitration.enabled is False
    assert load(multi(camera("a", group="up"), camera("b", group="down"))).arbitration.enabled is False
    # Asking for it cannot switch it on when there is nothing to arbitrate.
    assert load(multi(camera("kitchen"), arbitration={"enabled": True})).arbitration.enabled is False


def test_arbitration_can_be_switched_off_and_tuned():
    arbitration = load(
        multi(
            camera("living_room"),
            camera("kitchen"),
            arbitration={"enabled": False, "window_ms": 400, "tie_margin_db": 1.5, "presence": "none", "log_decisions": False},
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
        ({"window_ms": 10}, "'arbitration.window_ms' must be between 50 and 2000"),
        ({"window_ms": 250.5}, "'arbitration.window_ms' must be a whole number"),
        ({"tie_margin_db": -1}, "'arbitration.tie_margin_db' must be between 0 and 12"),
        ({"echo_tail_ms": "3000"}, "'arbitration.echo_tail_ms' must be a number"),
        ({"presence": "motion"}, "'arbitration.presence' must be"),
        ({"enabled": "yes"}, "'arbitration.enabled' must be true or false"),
    ],
)
def test_arbitration_settings_are_validated(settings, fragment):
    assert fragment in error(multi(camera("living_room"), camera("kitchen"), arbitration=settings))


def test_arbitration_must_be_an_object():
    assert "'arbitration' must be an object" in error(multi(camera("kitchen"), arbitration=[]))


# --- output documents --------------------------------------------------------


def test_runtime_document_has_cameras_but_no_protect_login():
    document = runtime_document(load(multi(camera("living_room"), camera("kitchen"), wake_model="hey_jarvis")))

    assert [entry["id"] for entry in document["cameras"]] == ["living_room", "kitchen"]
    assert document["cameras"][0]["mic_source"] == "ucv_living_room_mic"
    assert document["wake_model"] == "hey_jarvis"
    assert document["arbitration"]["window_ms"] == 250
    assert "LOCAL_PASSWORD" not in repr(document)
    assert "LOCAL_USERNAME" not in repr(document)


def test_credentials_document_matches_what_the_speaker_bridge_reads():
    assert credentials_document(load({**LEGACY, "verify_tls": True})) == {
        "controller": "PROTECT_CONTROLLER",
        "username": "LOCAL_USERNAME",
        "password": "LOCAL_PASSWORD",
        "verifyTls": True,
    }
