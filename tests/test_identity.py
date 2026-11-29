import json
import stat

import pytest

from ucv.identity import ESPHOME_PORTS, IdentityError, assign
from ucv.prepare import main, prepare

LEGACY_MAC = "4a:4d:78:39:6b:15"


def no_detection():
    raise AssertionError("the container MAC must not be consulted here")


def counting_bytes():
    """Deterministic stand-in for secrets.token_bytes: 01.., 02.., 03.. in turn."""
    state = {"calls": 0}

    def produce(length):
        state["calls"] += 1
        return bytes([state["calls"]] * length)

    return produce


def multi(lva_dir, *camera_ids, random_bytes=None):
    return assign(list(camera_ids), lva_dir, False, no_detection, random_bytes or counting_bytes())


# --- single camera -----------------------------------------------------------


def test_first_single_camera_start_stores_the_detected_mac(tmp_path):
    identities = assign(["default"], tmp_path, True, lambda: "4A:4D:78:39:6B:15")

    identity = identities["default"]
    assert identity.mac == LEGACY_MAC
    assert (identity.esphome_port, identity.peripheral_port, identity.peripheral_host) == (6053, 6055, "0.0.0.0")
    assert identity.preferences_file == "/app/configuration/preferences.json"

    stored = tmp_path / "device-mac"
    assert stored.read_text() == LEGACY_MAC + "\n"
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600


def test_single_camera_restart_reuses_the_stored_mac(tmp_path):
    (tmp_path / "device-mac").write_text(LEGACY_MAC + "\n")

    assert assign(["default"], tmp_path, True, no_detection)["default"].mac == LEGACY_MAC


def test_single_camera_refuses_a_bad_or_symlinked_mac_file(tmp_path):
    (tmp_path / "device-mac").write_text("not a mac\n")
    with pytest.raises(IdentityError, match="invalid"):
        assign(["default"], tmp_path, True, no_detection)

    (tmp_path / "device-mac").unlink()
    (tmp_path / "elsewhere").write_text(LEGACY_MAC)
    (tmp_path / "device-mac").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(IdentityError, match="not a regular file"):
        assign(["default"], tmp_path, True, no_detection)


def test_single_camera_needs_a_detectable_mac(tmp_path):
    with pytest.raises(IdentityError, match="Unable to detect"):
        assign(["default"], tmp_path, True, lambda: None)


# --- several cameras ---------------------------------------------------------


def test_new_cameras_get_distinct_local_macs_and_ports(tmp_path):
    identities = multi(tmp_path, "living_room", "kitchen")

    living, kitchen = identities["living_room"], identities["kitchen"]
    assert living.mac == "02:01:01:01:01:01"
    assert kitchen.mac == "02:02:02:02:02:02"
    assert (living.esphome_port, kitchen.esphome_port) == (6053, 6063)
    assert (living.peripheral_port, kitchen.peripheral_port) == (6055, 6065)
    assert living.preferences_file == str(tmp_path / "cameras" / "living_room" / "preferences.json")

    stored = tmp_path / "cameras" / "kitchen" / "identity.json"
    assert json.loads(stored.read_text()) == {"mac": "02:02:02:02:02:02", "esphome_port": 6063}
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600


def test_only_the_first_ports_peripheral_api_is_exposed(tmp_path):
    identities = multi(tmp_path, "living_room", "kitchen")

    assert identities["living_room"].peripheral_host == "0.0.0.0"
    assert identities["kitchen"].peripheral_host == "127.0.0.1"


def test_identities_survive_a_restart(tmp_path):
    first = multi(tmp_path, "living_room", "kitchen")
    second = multi(tmp_path, "living_room", "kitchen")

    assert first == second


def test_reordering_the_list_does_not_swap_devices(tmp_path):
    first = multi(tmp_path, "living_room", "kitchen")
    reordered = multi(tmp_path, "kitchen", "living_room")

    assert reordered["kitchen"] == first["kitchen"]
    assert reordered["living_room"] == first["living_room"]


def test_adding_a_camera_leaves_the_others_alone(tmp_path):
    first = multi(tmp_path, "living_room", "kitchen")
    grown = multi(tmp_path, "hall", "living_room", "kitchen")

    assert grown["living_room"] == first["living_room"]
    assert grown["kitchen"] == first["kitchen"]
    assert grown["hall"].esphome_port == 6073
    assert grown["hall"].mac not in {first["living_room"].mac, first["kitchen"].mac}


def test_a_removed_cameras_port_is_reused_and_it_gets_another_if_it_returns(tmp_path):
    multi(tmp_path, "living_room", "kitchen")
    without_living = multi(tmp_path, "kitchen", "hall")
    assert without_living["kitchen"].esphome_port == 6063
    assert without_living["hall"].esphome_port == 6053

    everyone = multi(tmp_path, "kitchen", "hall", "living_room")
    ports = [everyone[camera].esphome_port for camera in ("kitchen", "hall", "living_room")]
    assert ports == [6063, 6053, 6073]


def test_four_cameras_use_every_port_once(tmp_path):
    identities = multi(tmp_path, "a", "b", "c", "d")

    assert sorted(identity.esphome_port for identity in identities.values()) == list(ESPHOME_PORTS)
    assert len({identity.mac for identity in identities.values()}) == 4


def test_a_generated_mac_that_collides_is_drawn_again(tmp_path):
    repeats = iter([b"\x09" * 5, b"\x09" * 5, b"\x0a" * 5])

    identities = multi(tmp_path, "living_room", "kitchen", random_bytes=lambda length: next(repeats))

    assert identities["living_room"].mac == "02:09:09:09:09:09"
    assert identities["kitchen"].mac == "02:0a:0a:0a:0a:0a"


def test_a_corrupt_identity_file_is_replaced(tmp_path):
    multi(tmp_path, "living_room", "kitchen")
    (tmp_path / "cameras" / "kitchen" / "identity.json").write_text("{not json")

    identities = multi(tmp_path, "living_room", "kitchen")

    assert identities["kitchen"].esphome_port == 6063
    assert json.loads((tmp_path / "cameras" / "kitchen" / "identity.json").read_text())["mac"] == identities["kitchen"].mac


# --- moving from one camera to several ---------------------------------------


def test_the_first_camera_adopts_the_single_camera_device(tmp_path):
    (tmp_path / "device-mac").write_text(LEGACY_MAC + "\n")
    (tmp_path / "configuration").mkdir()
    (tmp_path / "configuration" / "preferences.json").write_text('{"volume": 0.4}')

    identities = multi(tmp_path, "living_room", "kitchen")

    assert identities["living_room"].mac == LEGACY_MAC
    assert identities["living_room"].esphome_port == 6053
    assert identities["kitchen"].mac != LEGACY_MAC
    assert (tmp_path / "cameras" / "living_room" / "preferences.json").read_text() == '{"volume": 0.4}'
    # The single-camera files stay, so switching back still finds them.
    assert (tmp_path / "device-mac").exists()
    assert (tmp_path / "configuration" / "preferences.json").exists()


def test_adoption_happens_only_once(tmp_path):
    (tmp_path / "device-mac").write_text(LEGACY_MAC + "\n")
    multi(tmp_path, "living_room", "kitchen")

    later = multi(tmp_path, "hall", "living_room", "kitchen")

    assert later["living_room"].mac == LEGACY_MAC
    assert later["hall"].mac != LEGACY_MAC


def test_adoption_does_not_overwrite_existing_camera_preferences(tmp_path):
    (tmp_path / "device-mac").write_text(LEGACY_MAC + "\n")
    (tmp_path / "configuration").mkdir()
    (tmp_path / "configuration" / "preferences.json").write_text('{"volume": 0.4}')
    (tmp_path / "cameras" / "living_room").mkdir(parents=True)
    (tmp_path / "cameras" / "living_room" / "preferences.json").write_text('{"volume": 0.9}')

    multi(tmp_path, "living_room")

    assert (tmp_path / "cameras" / "living_room" / "preferences.json").read_text() == '{"volume": 0.9}'


# --- the prepare step the supervisor script runs ------------------------------

OPTIONS = {
    "protect_controller": "PROTECT_CONTROLLER",
    "protect_username": "LOCAL_USERNAME",
    "protect_password": "LOCAL_PASSWORD",
    "verify_tls": False,
    "mic_rate": 16000,
    "debug_logging": False,
}


def write_options(tmp_path, **extra):
    path = tmp_path / "options.json"
    path.write_text(json.dumps({**OPTIONS, **extra}))
    return path


def two_cameras():
    return [
        {"id": "living_room", "name": "Living Room Camera", "rtsp_url": "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_1?enableSrtp", "protect_camera": "Camera Name 1"},
        {"id": "kitchen", "name": "Kitchen Camera", "rtsp_url": "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_2?enableSrtp", "protect_camera": "Camera Name 2"},
    ]


def test_prepare_writes_private_runtime_and_credential_files(tmp_path):
    options = write_options(tmp_path, cameras=two_cameras())
    runtime, data = tmp_path / "run", tmp_path / "data"

    lines = prepare(options, runtime, data, no_detection)

    document = json.loads((runtime / "config.json").read_text())
    assert [entry["id"] for entry in document["cameras"]] == ["living_room", "kitchen"]
    assert [entry["esphome_port"] for entry in document["cameras"]] == [6053, 6063]
    assert document["cameras"][1]["mic_source"] == "ucv_kitchen_mic"
    assert document["cameras"][1]["preferences_file"] == str(data / "lva" / "cameras" / "kitchen" / "preferences.json")
    assert "LOCAL_PASSWORD" not in (runtime / "config.json").read_text()

    assert json.loads((data / "ufp.json").read_text())["password"] == "LOCAL_PASSWORD"
    for path in (runtime / "config.json", data / "ufp.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    assert lines[0] == "Camera 'living_room' (Living Room Camera): ESPHome port 6053"
    assert lines[1] == "Camera 'kitchen' (Kitchen Camera): ESPHome port 6063"
    assert not any("STREAM_ID" in line or "LOCAL_" in line for line in lines)


def test_prepare_for_a_single_camera_is_silent_and_uses_the_historical_layout(tmp_path):
    options = write_options(tmp_path, rtsp_url="rtsp://PROTECT_CONTROLLER:7447/STREAM_ID", protect_camera="Camera Name", client_name="unifi-camera-satellite")
    runtime, data = tmp_path / "run", tmp_path / "data"

    lines = prepare(options, runtime, data, lambda: LEGACY_MAC)

    assert lines == []
    (camera,) = json.loads((runtime / "config.json").read_text())["cameras"]
    assert camera["mic_source"] == "camera_mic"
    assert camera["out_sink"] == "lva_out"
    assert (camera["mac"], camera["esphome_port"], camera["peripheral_port"]) == (LEGACY_MAC, 6053, 6055)
    assert camera["preferences_file"] == "/app/configuration/preferences.json"
    assert (data / "lva" / "device-mac").read_text().strip() == LEGACY_MAC


def test_main_reports_configuration_errors_without_a_traceback(tmp_path, capsys):
    options = write_options(tmp_path, cameras=two_cameras() + two_cameras())

    code = main([str(options), str(tmp_path / "run"), str(tmp_path / "data")])

    captured = capsys.readouterr()
    assert code == 1
    assert "id 'living_room' is already used" in captured.err
    assert "Traceback" not in captured.err
    assert not (tmp_path / "run" / "config.json").exists()


def test_main_rejects_unreadable_options_and_bad_usage(tmp_path, capsys):
    assert main([str(tmp_path / "missing.json"), str(tmp_path / "run"), str(tmp_path / "data")]) == 1
    assert "unavailable or not valid JSON" in capsys.readouterr().err

    assert main([]) == 2
