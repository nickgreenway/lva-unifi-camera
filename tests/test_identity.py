import json
import stat

import pytest

from ucv.identity import IdentityError, assign
from ucv.prepare import main, prepare

FIRST_MAC = "4a:4d:78:39:6b:15"


def no_detection():
    raise AssertionError("the container MAC must not be consulted here")


def counting_bytes():
    """Deterministic stand-in for secrets.token_bytes: 01.., 02.., 03.. in turn."""
    state = {"calls": 0}

    def produce(length):
        state["calls"] += 1
        return bytes([state["calls"]] * length)

    return produce


def with_first_mac(lva_dir):
    lva_dir.mkdir(parents=True, exist_ok=True)
    (lva_dir / "device-mac").write_text(FIRST_MAC + "\n")
    return lva_dir


# --- slot 1: the original single-camera identity ------------------------------


def test_first_start_stores_the_detected_mac(tmp_path):
    identity = assign([1], tmp_path, lambda: "4A:4D:78:39:6B:15")[1]

    assert identity.mac == FIRST_MAC
    assert (identity.esphome_port, identity.peripheral_port, identity.peripheral_host) == (6053, 6055, "0.0.0.0")
    assert identity.preferences_file == "/app/configuration/preferences.json"

    stored = tmp_path / "device-mac"
    assert stored.read_text() == FIRST_MAC + "\n"
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600


def test_a_restart_reuses_the_stored_mac(tmp_path):
    with_first_mac(tmp_path)

    assert assign([1], tmp_path, no_detection)[1].mac == FIRST_MAC


def test_a_bad_or_symlinked_mac_file_is_refused(tmp_path):
    (tmp_path / "device-mac").write_text("not a mac\n")
    with pytest.raises(IdentityError, match="invalid"):
        assign([1], tmp_path, no_detection)

    (tmp_path / "device-mac").unlink()
    (tmp_path / "elsewhere").write_text(FIRST_MAC)
    (tmp_path / "device-mac").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(IdentityError, match="not a regular file"):
        assign([1], tmp_path, no_detection)


def test_slot_one_needs_a_detectable_mac(tmp_path):
    with pytest.raises(IdentityError, match="Unable to detect"):
        assign([1], tmp_path, lambda: None)


# --- further slots -----------------------------------------------------------


def test_each_slot_has_its_own_port_and_mac(tmp_path):
    with_first_mac(tmp_path)

    identities = assign([1, 2, 3, 4], tmp_path, no_detection, counting_bytes())

    assert [identities[slot].esphome_port for slot in (1, 2, 3, 4)] == [6053, 6063, 6073, 6083]
    assert [identities[slot].peripheral_port for slot in (1, 2, 3, 4)] == [6055, 6065, 6075, 6085]
    assert identities[1].mac == FIRST_MAC
    assert identities[2].mac == "02:01:01:01:01:01"
    assert identities[3].mac == "02:02:02:02:02:02"
    assert len({identity.mac for identity in identities.values()}) == 4


def test_only_slot_ones_peripheral_api_is_exposed(tmp_path):
    identities = assign([1, 2], with_first_mac(tmp_path), no_detection)

    assert identities[1].peripheral_host == "0.0.0.0"
    assert identities[2].peripheral_host == "127.0.0.1"


def test_a_new_slot_stores_its_mac_privately_and_keeps_its_own_preferences(tmp_path):
    identity = assign([1, 2], with_first_mac(tmp_path), no_detection, counting_bytes())[2]

    stored = tmp_path / "cameras" / "camera_2" / "identity.json"
    assert json.loads(stored.read_text()) == {"mac": identity.mac}
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    assert identity.preferences_file == str(tmp_path / "cameras" / "camera_2" / "preferences.json")


def test_identities_survive_a_restart(tmp_path):
    with_first_mac(tmp_path)

    assert assign([1, 2, 3], tmp_path, no_detection) == assign([1, 2, 3], tmp_path, no_detection)


def test_adding_a_second_camera_keeps_the_first_cameras_device(tmp_path):
    alone = assign([1], with_first_mac(tmp_path), no_detection)[1]

    together = assign([1, 2], tmp_path, no_detection)

    assert together[1] == alone
    assert together[2].mac != alone.mac


def test_a_slot_keeps_its_identity_when_others_come_and_go(tmp_path):
    with_first_mac(tmp_path)
    before = assign([1, 2, 3], tmp_path, no_detection)

    without_two = assign([1, 3], tmp_path, no_detection)
    back_again = assign([1, 2, 3], tmp_path, no_detection)

    assert without_two[3] == before[3]
    assert back_again == before


def test_a_slot_other_than_one_does_not_need_the_container_mac(tmp_path):
    identity = assign([2], tmp_path, no_detection, counting_bytes())[2]

    assert (identity.mac, identity.esphome_port) == ("02:01:01:01:01:01", 6063)
    assert not (tmp_path / "device-mac").exists()


def test_a_generated_mac_that_collides_is_drawn_again(tmp_path):
    repeats = iter([b"\x09" * 5, b"\x09" * 5, b"\x0a" * 5])

    identities = assign([2, 3], tmp_path, no_detection, lambda length: next(repeats))

    assert identities[2].mac == "02:09:09:09:09:09"
    assert identities[3].mac == "02:0a:0a:0a:0a:0a"


def test_a_corrupt_identity_file_is_replaced(tmp_path):
    with_first_mac(tmp_path)
    assign([1, 2], tmp_path, no_detection)
    path = tmp_path / "cameras" / "camera_2" / "identity.json"
    path.write_text("{not json")

    identity = assign([1, 2], tmp_path, no_detection)[2]

    assert json.loads(path.read_text()) == {"mac": identity.mac}


def test_a_slot_number_without_a_port_is_refused(tmp_path):
    with pytest.raises(IdentityError, match="only 4 cameras"):
        assign([5], tmp_path, no_detection)


# --- the prepare step the supervisor script runs ------------------------------

OPTIONS = {
    "protect_controller": "PROTECT_CONTROLLER",
    "protect_username": "LOCAL_USERNAME",
    "protect_password": "LOCAL_PASSWORD",
    "verify_tls": False,
    "mic_rate": 16000,
    "debug_logging": False,
    "rtsp_url": "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_1?enableSrtp",
    "protect_camera": "Camera Name 1",
    "client_name": "unifi-camera-satellite",
}

SECOND_CAMERA = {
    "camera_2_rtsp_url": "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_2?enableSrtp",
    "camera_2_protect_camera": "Camera Name 2",
    "camera_2_name": "Kitchen Camera",
}


def write_options(tmp_path, **extra):
    path = tmp_path / "options.json"
    path.write_text(json.dumps({**OPTIONS, **extra}))
    return path


def test_prepare_writes_private_runtime_and_credential_files(tmp_path):
    options = write_options(tmp_path, client_name="Living Room Camera", **SECOND_CAMERA)
    runtime, data = tmp_path / "run", tmp_path / "data"

    lines = prepare(options, runtime, data, lambda: FIRST_MAC)

    document = json.loads((runtime / "config.json").read_text())
    assert [entry["id"] for entry in document["cameras"]] == ["camera_1", "camera_2"]
    assert [entry["esphome_port"] for entry in document["cameras"]] == [6053, 6063]
    assert document["cameras"][0]["mac"] == FIRST_MAC
    assert document["cameras"][0]["preferences_file"] == "/app/configuration/preferences.json"
    assert document["cameras"][1]["mic_source"] == "ucv_camera_2_mic"
    assert document["cameras"][1]["preferences_file"] == str(data / "lva" / "cameras" / "camera_2" / "preferences.json")
    assert "LOCAL_PASSWORD" not in (runtime / "config.json").read_text()

    assert json.loads((data / "ufp.json").read_text())["password"] == "LOCAL_PASSWORD"
    for path in (runtime / "config.json", data / "ufp.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    assert lines[0] == "Camera 1 (Living Room Camera): ESPHome port 6053"
    assert lines[1] == "Camera 2 (Kitchen Camera): ESPHome port 6063"
    assert lines[2] == "Closest-camera selection is on: when several cameras hear the wake word, one answers."
    assert document["hook"] is True
    assert not any("STREAM_ID" in line or "LOCAL_" in line for line in lines)


def test_prepare_for_one_camera_is_silent_and_uses_the_historical_layout(tmp_path):
    options = write_options(tmp_path)
    runtime, data = tmp_path / "run", tmp_path / "data"

    lines = prepare(options, runtime, data, lambda: FIRST_MAC)

    assert lines == []
    (camera,) = json.loads((runtime / "config.json").read_text())["cameras"]
    assert camera["mic_source"] == "camera_mic"
    assert camera["out_sink"] == "lva_out"
    assert camera["name"] == "unifi-camera-satellite"
    assert (camera["mac"], camera["esphome_port"], camera["peripheral_port"]) == (FIRST_MAC, 6053, 6055)
    assert camera["preferences_file"] == "/app/configuration/preferences.json"
    assert (data / "lva" / "device-mac").read_text().strip() == FIRST_MAC


def test_main_reports_configuration_errors_without_a_traceback(tmp_path, capsys):
    options = write_options(tmp_path, camera_2_rtsp_url="rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_2?enableSrtp")

    code = main([str(options), str(tmp_path / "run"), str(tmp_path / "data")])

    captured = capsys.readouterr()
    assert code == 1
    assert "Camera 2: the Protect camera name is required" in captured.err
    assert "Traceback" not in captured.err
    assert not (tmp_path / "run" / "config.json").exists()


def test_main_rejects_unreadable_options_and_bad_usage(tmp_path, capsys):
    assert main([str(tmp_path / "missing.json"), str(tmp_path / "run"), str(tmp_path / "data")]) == 1
    assert "unavailable or not valid JSON" in capsys.readouterr().err

    assert main([]) == 2
