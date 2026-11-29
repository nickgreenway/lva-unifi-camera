"""Make the add-on's Python package importable without building the image."""

import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "unifi-camera-voice" / "rootfs" / "opt" / "unifi-camera-voice" / "python"

sys.path.insert(0, str(PACKAGE_ROOT))
