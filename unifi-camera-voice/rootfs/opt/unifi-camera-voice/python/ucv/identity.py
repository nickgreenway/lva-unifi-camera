"""Give each camera slot a stable ESPHome identity: a MAC address and a port.

Home Assistant recognises a satellite by its MAC address and reaches it on a
fixed port, so both must survive restarts and updates. The port follows from
the slot number. The MAC address is created once and stored in the add-on's
data directory.

Slot 1 uses the files a single-camera installation has always used, so that
camera is the same Home Assistant device whether or not other slots are in
use.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence

# The container ports the add-on publishes (config.yaml), by slot.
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
    slots: Sequence[int],
    lva_dir: Path,
    detect_mac: Callable[[], Optional[str]],
    random_bytes: Callable[[int], bytes] = secrets.token_bytes,
) -> Dict[int, Identity]:
    """Return the identity of every slot in use, creating and persisting any that are new.

    `lva_dir` is the add-on's persistent Linux Voice Assistant directory
    (`/data/lva`). `detect_mac` is only called the first time slot 1 starts.
    """
    identities: Dict[int, Identity] = {}
    used_macs = set()

    for slot in sorted(slots):
        if not 1 <= slot <= len(ESPHOME_PORTS):
            raise IdentityError(f"Camera {slot} has no port: only {len(ESPHOME_PORTS)} cameras are supported.")

        if slot == 1:
            mac = _first_slot_mac(lva_dir, detect_mac)
            preferences_file = LEGACY_PREFERENCES_FILE
        else:
            slot_dir = lva_dir / "cameras" / f"camera_{slot}"
            path = slot_dir / "identity.json"
            mac = _read_mac(path)
            if mac is None or mac in used_macs:
                mac = None
                while mac is None or mac in used_macs:
                    mac = _locally_administered_mac(random_bytes)
                _write_text(path, json.dumps({"mac": mac}, indent=2) + "\n")
            preferences_file = str(slot_dir / "preferences.json")

        used_macs.add(mac)
        port = ESPHOME_PORTS[slot - 1]
        identities[slot] = Identity(
            mac=mac,
            esphome_port=port,
            peripheral_port=port + PERIPHERAL_PORT_OFFSET,
            # Only slot 1's peripheral API is published; the API has no
            # authentication, so the others stay on loopback.
            peripheral_host="0.0.0.0" if slot == 1 else "127.0.0.1",
            preferences_file=preferences_file,
        )

    return identities


# ----------------------------------------------------------------------------


def _valid_mac(value: object) -> Optional[str]:
    if isinstance(value, str) and _MAC_PATTERN.fullmatch(value.strip().lower()):
        return value.strip().lower()
    return None


def _first_slot_mac(lva_dir: Path, detect_mac: Callable[[], Optional[str]]) -> str:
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


def _read_mac(path: Path) -> Optional[str]:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _valid_mac(data.get("mac")) if isinstance(data, dict) else None


def _locally_administered_mac(random_bytes: Callable[[int], bytes]) -> str:
    # 02 = locally administered, unicast: cannot collide with a real device.
    return ":".join(f"{octet:02x}" for octet in (0x02, *random_bytes(5)))


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)
