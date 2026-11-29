"""Validate the add-on options and write what the supervisor script needs.

Usage: python3 -m ucv.prepare OPTIONS_JSON RUNTIME_DIR DATA_DIR

Writes RUNTIME_DIR/config.json (cameras with their identities) and
DATA_DIR/ufp.json (the Protect login for the speaker bridge), both readable
by the owner only. Prints one line per camera; never prints an option value
that could be a secret.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable, List, Optional

from . import config as config_module
from . import identity as identity_module


def detect_container_mac() -> Optional[str]:
    """The MAC address Linux Voice Assistant would pick by itself."""
    try:
        from getmac import get_mac_address  # type: ignore[import-not-found]
        from linux_voice_assistant.util import get_default_interface  # type: ignore[import-not-found]
    except ImportError:
        return None

    return get_mac_address(interface=get_default_interface())


def prepare(options_path: Path, runtime_dir: Path, data_dir: Path, detect_mac: Callable[[], Optional[str]] = detect_container_mac) -> List[str]:
    """Do the work and return the lines to log."""
    try:
        options = json.loads(options_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise config_module.ConfigError("Home Assistant add-on configuration is unavailable or not valid JSON.") from error

    config = config_module.load(options)
    identities = identity_module.assign([camera.slot for camera in config.cameras], data_dir / "lva", detect_mac)

    document = config_module.runtime_document(config)
    for camera in document["cameras"]:
        camera.update(vars(identities[camera["slot"]]))

    _write_private(runtime_dir / "config.json", document)
    _write_private(data_dir / "ufp.json", config_module.credentials_document(config))

    if config.legacy:
        return []

    lines = [f"Camera {camera['slot']} ({camera['name']}): ESPHome port {camera['esphome_port']}" for camera in document["cameras"]]
    if config.arbitration.enabled:
        lines.append("Closest-camera selection is on: when several cameras hear the wake word, one answers.")
    elif len(config.cameras) > 1:
        lines.append("Closest-camera selection is off: each camera answers on its own.")
    return lines


def _write_private(path: Path, document: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def main(argv: Optional[List[str]] = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 3:
        print("Usage: python3 -m ucv.prepare OPTIONS_JSON RUNTIME_DIR DATA_DIR", file=sys.stderr)
        return 2

    try:
        lines = prepare(Path(arguments[0]), Path(arguments[1]), Path(arguments[2]))
    except (config_module.ConfigError, identity_module.IdentityError) as error:
        print(str(error), file=sys.stderr)
        return 1

    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
