"""Turn the add-on's options into a validated description of the cameras to run.

The same code path serves both shapes of configuration:

* legacy single camera: `rtsp_url`, `protect_camera` and `client_name` at the
  top level, `cameras` empty. The result keeps the historical PulseAudio names,
  ports and data paths so an existing installation behaves exactly as before.
* multi camera: a `cameras` list, each entry keyed by a stable `id`.

Nothing here touches the filesystem or the network, and error messages never
include option values, because several of them are secrets.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

MAX_CAMERAS = 4
LEGACY_CAMERA_ID = "default"
DEFAULT_GROUP = "default"
DEFAULT_CLIENT_NAME = "unifi-camera-satellite"

_ID_PATTERN = re.compile(r"[a-z0-9_]{1,24}")
_RTSP_PATTERN = re.compile(r"rtsps?://\S+/\S+")
_LEGACY_CAMERA_KEYS = ("rtsp_url", "protect_camera")


class ConfigError(ValueError):
    """The configuration cannot be used. The message is safe to log."""


@dataclass(frozen=True)
class Camera:
    id: str
    name: str
    rtsp_url: str
    protect_camera: str
    group: str
    gain_offset_db: float
    mic_source: str
    out_sink: str


@dataclass(frozen=True)
class Arbitration:
    enabled: bool
    window_ms: int
    tie_margin_db: float
    confidence_weight_db: float
    energy_window_ms: int
    echo_tail_ms: int
    presence: str
    presence_hold_s: int
    log_decisions: bool


@dataclass(frozen=True)
class Config:
    legacy: bool
    cameras: Tuple[Camera, ...]
    arbitration: Arbitration
    protect_controller: str
    protect_username: str
    protect_password: str
    verify_tls: bool
    mic_rate: int
    debug_logging: bool
    wake_model: Optional[str]


# (key, type, default, minimum, maximum)
_ARBITRATION_NUMBERS = (
    ("window_ms", int, 250, 50, 2000),
    ("tie_margin_db", float, 3.0, 0.0, 12.0),
    ("confidence_weight_db", float, 6.0, 0.0, 24.0),
    ("energy_window_ms", int, 1000, 200, 2000),
    ("echo_tail_ms", int, 3000, 0, 10000),
    ("presence_hold_s", int, 10, 0, 120),
)
_PRESENCE_SOURCES = ("protect", "none")


def load(options: Mapping[str, Any]) -> Config:
    """Validate add-on options and return the normalised configuration."""
    if not isinstance(options, Mapping):
        raise ConfigError("The add-on configuration is not an object.")

    raw_cameras = options.get("cameras") or []
    if not isinstance(raw_cameras, list):
        raise ConfigError("'cameras' must be a list.")

    legacy = not raw_cameras
    if legacy:
        cameras = (_legacy_camera(options),)
    else:
        for key in _LEGACY_CAMERA_KEYS:
            if _text(options.get(key)):
                raise ConfigError(f"'{key}' is set at the top level and 'cameras' is also filled in. Move it into a 'cameras' entry and clear the top-level value.")
        cameras = _camera_list(raw_cameras)

    mic_rate = options.get("mic_rate", 16000)
    if isinstance(mic_rate, bool) or not isinstance(mic_rate, int) or not 8000 <= mic_rate <= 48000:
        raise ConfigError("Microphone sample rate must be between 8000 and 48000 Hz.")

    return Config(
        legacy=legacy,
        cameras=cameras,
        arbitration=_arbitration(options.get("arbitration"), cameras),
        protect_controller=_required(options, "protect_controller", "Protect controller"),
        protect_username=_required(options, "protect_username", "Protect username"),
        protect_password=_required(options, "protect_password", "Protect password"),
        verify_tls=_boolean(options.get("verify_tls", False), "verify_tls"),
        mic_rate=mic_rate,
        debug_logging=_boolean(options.get("debug_logging", False), "debug_logging"),
        wake_model=_text(options.get("wake_model")) or None,
    )


def runtime_document(config: Config) -> Dict[str, Any]:
    """The JSON the supervisor script and the bridges read. Contains the RTSP URLs."""
    return {
        "legacy": config.legacy,
        "mic_rate": config.mic_rate,
        "debug_logging": config.debug_logging,
        "wake_model": config.wake_model,
        "arbitration": dict(vars(config.arbitration)),
        "cameras": [dict(vars(camera)) for camera in config.cameras],
    }


def credentials_document(config: Config) -> Dict[str, Any]:
    """The Protect login in the shape the speaker bridge expects."""
    return {
        "controller": config.protect_controller,
        "username": config.protect_username,
        "password": config.protect_password,
        "verifyTls": config.verify_tls,
    }


# ----------------------------------------------------------------------------


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _required(options: Mapping[str, Any], key: str, label: str) -> str:
    value = _text(options.get(key))
    if not value:
        raise ConfigError(f"{label} is required. Configure it on the add-on Configuration tab.")
    return value


def _boolean(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"'{key}' must be true or false.")
    return value


def _rtsp_url(value: Any, where: str) -> str:
    url = _text(value)
    if not url:
        raise ConfigError(f"{where}: the RTSP(S) URL is required.")
    if not _RTSP_PATTERN.fullmatch(url):
        raise ConfigError(f"{where}: the RTSP(S) URL must begin with rtsp:// or rtsps:// and include a stream path.")
    return url


def _legacy_camera(options: Mapping[str, Any]) -> Camera:
    protect_camera = _text(options.get("protect_camera"))
    if not protect_camera:
        raise ConfigError("Protect camera name is required. Configure it on the add-on Configuration tab.")

    return Camera(
        id=LEGACY_CAMERA_ID,
        name=_text(options.get("client_name")) or DEFAULT_CLIENT_NAME,
        rtsp_url=_rtsp_url(options.get("rtsp_url"), "Camera"),
        protect_camera=protect_camera,
        group=DEFAULT_GROUP,
        gain_offset_db=0.0,
        mic_source="camera_mic",
        out_sink="lva_out",
    )


def _camera_list(raw_cameras: List[Any]) -> Tuple[Camera, ...]:
    if len(raw_cameras) > MAX_CAMERAS:
        raise ConfigError(f"At most {MAX_CAMERAS} cameras are supported; {len(raw_cameras)} are configured.")

    cameras: List[Camera] = []
    seen_ids: Dict[str, int] = {}
    seen_protect: Dict[str, str] = {}
    seen_names: Dict[str, str] = {}

    for position, raw in enumerate(raw_cameras, start=1):
        where = f"Camera {position}"
        if not isinstance(raw, Mapping):
            raise ConfigError(f"{where}: each camera must be an object with id, name, rtsp_url and protect_camera.")

        camera_id = _text(raw.get("id"))
        if not _ID_PATTERN.fullmatch(camera_id):
            raise ConfigError(f"{where}: 'id' must be 1 to 24 characters of lowercase letters, digits or underscores.")
        if camera_id in seen_ids:
            raise ConfigError(f"{where}: id '{camera_id}' is already used by camera {seen_ids[camera_id]}.")
        seen_ids[camera_id] = position
        where = f"Camera '{camera_id}'"

        name = _text(raw.get("name"))
        if not name:
            raise ConfigError(f"{where}: 'name' is required.")
        if name.lower() in seen_names:
            raise ConfigError(f"{where}: its name is already used by camera '{seen_names[name.lower()]}'.")
        seen_names[name.lower()] = camera_id

        protect_camera = _text(raw.get("protect_camera"))
        if not protect_camera:
            raise ConfigError(f"{where}: 'protect_camera' is required.")
        if protect_camera.lower() in seen_protect:
            raise ConfigError(f"{where}: it points at the same Protect camera as '{seen_protect[protect_camera.lower()]}'.")
        seen_protect[protect_camera.lower()] = camera_id

        cameras.append(
            Camera(
                id=camera_id,
                name=name,
                rtsp_url=_rtsp_url(raw.get("rtsp_url"), where),
                protect_camera=protect_camera,
                group=_text(raw.get("group")) or DEFAULT_GROUP,
                gain_offset_db=_number(raw.get("gain_offset_db"), float, 0.0, -24.0, 24.0, f"{where}: 'gain_offset_db'"),
                mic_source=f"ucv_{camera_id}_mic",
                out_sink=f"ucv_{camera_id}_out",
            )
        )

    return tuple(cameras)


def _number(value: Any, kind: type, default: Any, minimum: float, maximum: float, label: str) -> Any:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{label} must be a number.")
    if kind is int and not float(value).is_integer():
        raise ConfigError(f"{label} must be a whole number.")
    if not minimum <= value <= maximum:
        raise ConfigError(f"{label} must be between {minimum:g} and {maximum:g}.")
    return kind(value)


def _arbitration(raw: Any, cameras: Tuple[Camera, ...]) -> Arbitration:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ConfigError("'arbitration' must be an object.")

    # Arbitration only has something to decide when cameras can hear each other.
    group_sizes: Dict[str, int] = {}
    for camera in cameras:
        group_sizes[camera.group] = group_sizes.get(camera.group, 0) + 1
    shared_group = any(size > 1 for size in group_sizes.values())

    enabled = raw.get("enabled")
    if enabled is None:
        enabled = shared_group
    enabled = _boolean(enabled, "arbitration.enabled") and shared_group

    presence = _text(raw.get("presence")) or "protect"
    if presence not in _PRESENCE_SOURCES:
        raise ConfigError("'arbitration.presence' must be 'protect' or 'none'.")

    numbers = {key: _number(raw.get(key), kind, default, minimum, maximum, f"'arbitration.{key}'") for key, kind, default, minimum, maximum in _ARBITRATION_NUMBERS}

    return Arbitration(
        enabled=enabled,
        presence=presence,
        log_decisions=_boolean(raw.get("log_decisions", True), "arbitration.log_decisions"),
        **numbers,
    )
