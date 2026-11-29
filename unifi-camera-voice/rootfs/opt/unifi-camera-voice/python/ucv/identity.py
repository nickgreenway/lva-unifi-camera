"""Give each camera a stable ESPHome identity: a MAC address and a port.

Home Assistant recognises a satellite by its MAC address and reaches it on a
fixed port, so both must survive restarts, updates and edits to the camera
list. They are stored per camera `id` under the add-on's data directory.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence

# The container ports the add-on publishes (config.yaml). The first is the
# historical single-camera port.
ESPHOME_PORTS = (6053, 6063, 6073, 6083)
PERIPHERAL_PORT_OFFSET = 2
LEGACY_PREFERENCES_FILE = "/app/configuration/preferences.json"

_MAC_PATTERN = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


class IdentityError(RuntimeError):
    """A stored identity is unusable. The message is safe to log."""


@dataclass(frozen=True)
class Identity:
    mac: str
    esphome_port: int
    peripheral_port: int
    peripheral_host: str
    preferences_file: str


def assign(
    camera_ids: Sequence[str],
    lva_dir: Path,
    legacy: bool,
    detect_mac: Callable[[], Optional[str]],
    random_bytes: Callable[[int], bytes] = secrets.token_bytes,
) -> Dict[str, Identity]:
    """Return the identity of every camera, creating and persisting any that are new.

    `lva_dir` is the add-on's persistent Linux Voice Assistant directory
    (`/data/lva`). `detect_mac` is only called when a single-camera
    installation starts for the first time.
    """
    if legacy:
        (camera_id,) = camera_ids
        return {camera_id: _identity(_legacy_mac(lva_dir, detect_mac), ESPHOME_PORTS[0], LEGACY_PREFERENCES_FILE)}

    if len(camera_ids) > len(ESPHOME_PORTS):
        raise IdentityError(f"Only {len(ESPHOME_PORTS)} cameras can be given a port.")

    cameras_dir = lva_dir / "cameras"
    stored = {camera_id: _read(cameras_dir / camera_id / "identity.json") for camera_id in camera_ids}
    fresh_install = not any(cameras_dir.glob("*/identity.json"))

    used_macs = {entry["mac"] for entry in stored.values() if entry}
    used_ports = set()
    identities: Dict[str, Identity] = {}

    for position, camera_id in enumerate(camera_ids):
        camera_dir = cameras_dir / camera_id
        entry = stored[camera_id]
        mac = entry["mac"] if entry else None
        port = entry["esphome_port"] if entry else None

        if mac is None:
            if position == 0 and fresh_install:
                # Switching from one camera to several: the first camera keeps the
                # existing Home Assistant device and its settings.
                mac = _adopt_legacy(lva_dir, camera_dir)
            while mac is None or mac in used_macs:
                mac = _locally_administered_mac(random_bytes)
            used_macs.add(mac)

        if port not in ESPHOME_PORTS or port in used_ports:
            reserved = {other["esphome_port"] for other_id, other in stored.items() if other and other_id != camera_id}
            free = [candidate for candidate in ESPHOME_PORTS if candidate not in used_ports and candidate not in reserved]
            free = free or [candidate for candidate in ESPHOME_PORTS if candidate not in used_ports]
            port = free[0]
        used_ports.add(port)

        if entry != {"mac": mac, "esphome_port": port}:
            _write(camera_dir / "identity.json", {"mac": mac, "esphome_port": port})

        identities[camera_id] = _identity(mac, port, str(camera_dir / "preferences.json"))

    return identities


# ----------------------------------------------------------------------------


def _identity(mac: str, esphome_port: int, preferences_file: str) -> Identity:
    return Identity(
        mac=mac,
        esphome_port=esphome_port,
        peripheral_port=esphome_port + PERIPHERAL_PORT_OFFSET,
        # Only the first port's peripheral API is published; the API has no
        # authentication, so the others stay on loopback.
        peripheral_host="0.0.0.0" if esphome_port == ESPHOME_PORTS[0] else "127.0.0.1",
        preferences_file=preferences_file,
    )


def _valid_mac(value: object) -> Optional[str]:
    if isinstance(value, str) and _MAC_PATTERN.fullmatch(value.strip().lower()):
        return value.strip().lower()
    return None


def _legacy_mac(lva_dir: Path, detect_mac: Callable[[], Optional[str]]) -> str:
    path = lva_dir / "device-mac"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise IdentityError("The persisted ESPHome device MAC is not a regular file.")

    if path.exists():
        mac = _valid_mac(path.read_text(encoding="utf-8"))
        if mac is None:
            raise IdentityError("The persisted ESPHome device MAC is invalid.")
        return mac

    mac = _valid_mac(detect_mac())
    if mac is None:
        raise IdentityError("Unable to detect a MAC address for the ESPHome device identity.")

    _write_text(path, mac + "\n")
    return mac


def _adopt_legacy(lva_dir: Path, camera_dir: Path) -> Optional[str]:
    path = lva_dir / "device-mac"
    if path.is_symlink() or not path.is_file():
        return None

    mac = _valid_mac(path.read_text(encoding="utf-8"))
    if mac is None:
        return None

    preferences = lva_dir / "configuration" / "preferences.json"
    target = camera_dir / "preferences.json"
    if preferences.is_file() and not preferences.is_symlink() and not target.exists():
        camera_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(preferences, target)

    return mac


def _locally_administered_mac(random_bytes: Callable[[int], bytes]) -> str:
    # 02 = locally administered, unicast: cannot collide with a real device.
    return ":".join(f"{octet:02x}" for octet in (0x02, *random_bytes(5)))


def _read(path: Path) -> Optional[Dict[str, object]]:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    if not isinstance(data, dict):
        return None
    mac = _valid_mac(data.get("mac"))
    port = data.get("esphome_port")
    if mac is None or isinstance(port, bool) or not isinstance(port, int):
        return None
    return {"mac": mac, "esphome_port": port}


def _write(path: Path, data: Dict[str, object]) -> None:
    _write_text(path, json.dumps(data, indent=2) + "\n")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)
