"""Loaded by Python at start-up when this directory is on PYTHONPATH.

The add-on puts it there only for Linux Voice Assistant processes that should
carry the camera hook (see ucv/lva_hook.py). Arming is cheap and does nothing
until LVA imports its satellite module; any failure leaves LVA untouched.
"""

import os
import sys

if os.environ.get("UCV_CAMERA_ID"):
    try:
        from ucv import lva_hook

        lva_hook.arm()
    except Exception as error:  # pylint: disable=broad-except
        print(f"[unifi-camera-voice] Camera hook unavailable ({error}); running as stock Linux Voice Assistant.", file=sys.stderr)
