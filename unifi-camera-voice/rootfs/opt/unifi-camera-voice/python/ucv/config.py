"""Turn the add-on's options into a validated description of the cameras to run.

Cameras are configured in numbered slots made of plain fields, so the Home
Assistant form needs no YAML:

* slot 1 is the original single-camera keys: `rtsp_url`, `protect_camera`
  and `client_name`;
* slots 2 to 4 are `camera_N_rtsp_url`, `camera_N_protect_camera` and
  `camera_N_name`.

A slot is in use when its RTSP URL or Protect camera name is filled in. With
only slot 1 in use the result keeps the historical PulseAudio names, so an
existing single-camera installation behaves exactly as before.

Nothing here touches the filesystem or the network, and error messages never
include option values, because several of them are secrets.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

MAX_CAMERAS = 4
DEFAULT_GROUP = "default"
DEFAULT_CLIENT_NAME = "unifi-camera-satellite"
DEFAULT_LISTENING_TIMEOUT_S = 15
DEFAULT_PREROLL_MS = 400

_RTSP_PATTERN = re.compile(r"rtsps?://\S+/\S+")


def slot_keys(slot: int) -> Dict[str, str]:
    """The option keys that describe one camera slot."""
    prefix = f"camera_{slot}_"
    keys = {field: prefix + field for field in ("rtsp_url", "protect_camera", "name", "group", "gain_offset_db")}
    if slot == 1:
        keys.update(rtsp_url="rtsp_url", protect_camera="protect_camera", name="client_name")
    return keys


class ConfigError(ValueError):
    """The configuration cannot be used. The message is safe to log."""


@dataclass(frozen=True)
class Camera:
    slot: int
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
    # Seconds an assistant may sit in "listening" without progress before it is reset; 0 = never.
    listening_timeout_s: int
    # Audio from before the wake-word detection sent ahead of the stream, so the
    # first word of the command is not lost; 0 = none.
    preroll_ms: int

    @property
    def hook_enabled(self) -> bool:
        """Whether the Linux Voice Assistant processes carry the camera hook."""
        return not self.legacy or self.listening_timeout_s > 0 or self.preroll_ms > 0


# (key, type, default, minimum, maximum)
_ARBITRATION_NUMBERS = (
    ("window_ms", int, 250, 50, 2000),
    ("tie_margin_db", float, 3.0, 0.0, 12.0),
    ("confidence_weight_db", float, 2.0, 0.0, 24.0),
    ("energy_window_ms", int, 1000, 200, 2000),
    ("echo_tail_ms", int, 3000, 0, 10000),
    ("presence_hold_s", int, 10, 0, 120),
)
_PRESENCE_SOURCES = ("protect", "none")


def load(options: Mapping[str, Any]) -> Config:
    """Validate add-on options and return the normalised configuration."""
    if not isinstance(options, Mapping):
        raise ConfigError("The add-on configuration is not an object.")

    cameras = _cameras(options)
    legacy = [camera.slot for camera in cameras] == [1]

    mic_rate = options.get("mic_rate", 16000)
    if isinstance(mic_rate, bool) or not isinstance(mic_rate, int) or not 8000 <= mic_rate <= 48000:
        raise ConfigError("Microphone sample rate must be between 8000 and 48000 Hz.")

    return Config(
        legacy=legacy,
        cameras=cameras,
        arbitration=_arbitration(options, cameras),
        protect_controller=_required(options, "protect_controller", "Protect controller"),
        protect_username=_required(options, "protect_username", "Protect username"),
        protect_password=_required(options, "protect_password", "Protect password"),
        verify_tls=_boolean(options.get("verify_tls", False), "verify_tls"),
        mic_rate=mic_rate,
        debug_logging=_boolean(options.get("debug_logging", False), "debug_logging"),
        wake_model=_text(options.get("wake_model")) or None,
        # A single-camera install stays stock unless the watchdog is asked for.
        listening_timeout_s=_number(options.get("listening_timeout_s"), int, 0 if legacy else DEFAULT_LISTENING_TIMEOUT_S, 0, 300, "'listening_timeout_s'"),
        preroll_ms=_number(options.get("preroll_ms"), int, 0 if legacy else DEFAULT_PREROLL_MS, 0, 1500, "'preroll_ms'"),
    )


def runtime_document(config: Config) -> Dict[str, Any]:
    """The JSON the supervisor script and the bridges read. Contains the RTSP URLs."""
    return {
        "legacy": config.legacy,
        "mic_rate": config.mic_rate,
        "debug_logging": config.debug_logging,
        "wake_model": config.wake_model,
        "listening_timeout_s": config.listening_timeout_s,
        "preroll_ms": config.preroll_ms,
        "hook": config.hook_enabled,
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


def _cameras(options: Mapping[str, Any]) -> Tuple[Camera, ...]:
    slots: List[Tuple[int, str, str]] = []
    for slot in range(1, MAX_CAMERAS + 1):
        keys = slot_keys(slot)
        url = _text(options.get(keys["rtsp_url"]))
        protect_camera = _text(options.get(keys["protect_camera"]))
        if not url and not protect_camera:
            continue

        if not url:
            raise ConfigError(f"Camera {slot}: the RTSP(S) URL is required.")
        if not _RTSP_PATTERN.fullmatch(url):
            raise ConfigError(f"Camera {slot}: the RTSP(S) URL must begin with rtsp:// or rtsps:// and include a stream path.")
        if not protect_camera:
            raise ConfigError(f"Camera {slot}: the Protect camera name is required.")
        slots.append((slot, url, protect_camera))

    if not slots:
        raise ConfigError("No camera is configured. Fill in the Camera 1 RTSP(S) URL and Protect camera name on the add-on Configuration tab.")

    legacy = [slot for slot, _, _ in slots] == [1]
    cameras: List[Camera] = []
    seen_urls: Dict[str, int] = {}
    seen_protect: Dict[str, int] = {}
    seen_names: Dict[str, int] = {}

    for slot, url, protect_camera in slots:
        keys = slot_keys(slot)

        if url in seen_urls:
            raise ConfigError(f"Camera {slot}: it has the same RTSP(S) URL as camera {seen_urls[url]}.")
        seen_urls[url] = slot

        if protect_camera.lower() in seen_protect:
            raise ConfigError(f"Camera {slot}: it has the same Protect camera name as camera {seen_protect[protect_camera.lower()]}.")
        seen_protect[protect_camera.lower()] = slot

        name = _text(options.get(keys["name"]))
        if legacy:
            name = name or DEFAULT_CLIENT_NAME
        elif not name or name == DEFAULT_CLIENT_NAME:
            # Several satellites need telling apart: fall back to the Protect name.
            name = protect_camera
        if name.lower() in seen_names:
            raise ConfigError(f"Camera {slot}: its Home Assistant name is already used by camera {seen_names[name.lower()]}.")
        seen_names[name.lower()] = slot

        camera_id = f"camera_{slot}"
        cameras.append(
            Camera(
                slot=slot,
                id=camera_id,
                name=name,
                rtsp_url=url,
                protect_camera=protect_camera,
                group=_text(options.get(keys["group"])) or DEFAULT_GROUP,
                gain_offset_db=_number(options.get(keys["gain_offset_db"]), float, 0.0, -24.0, 24.0, f"Camera {slot}: the gain offset"),
                mic_source="camera_mic" if legacy else f"ucv_{camera_id}_mic",
                out_sink="lva_out" if legacy else f"ucv_{camera_id}_out",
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


def _arbitration(options: Mapping[str, Any], cameras: Tuple[Camera, ...]) -> Arbitration:
    """Read the `arbitration_*` options."""

    def option(key: str) -> Any:
        return options.get(f"arbitration_{key}")

    # Arbitration only has something to decide when cameras can hear each other.
    group_sizes: Dict[str, int] = {}
    for camera in cameras:
        group_sizes[camera.group] = group_sizes.get(camera.group, 0) + 1
    shared_group = any(size > 1 for size in group_sizes.values())

    enabled = option("enabled")
    if enabled is None:
        enabled = shared_group
    enabled = _boolean(enabled, "arbitration_enabled") and shared_group

    presence = _text(option("presence")) or "protect"
    if presence not in _PRESENCE_SOURCES:
        raise ConfigError("'arbitration_presence' must be 'protect' or 'none'.")

    log_decisions = option("log_decisions")
    numbers = {key: _number(option(key), kind, default, minimum, maximum, f"'arbitration_{key}'") for key, kind, default, minimum, maximum in _ARBITRATION_NUMBERS}

    return Arbitration(
        enabled=enabled,
        presence=presence,
        log_decisions=True if log_decisions is None else _boolean(log_decisions, "arbitration_log_decisions"),
        **numbers,
    )
