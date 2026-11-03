"""Pure Zemote protocol helpers shared by entity platforms."""
from __future__ import annotations

import re
from typing import Any

_DEFAULT_RGB = (127, 127, 127)
FAN_SPEED_VALUES = (0, 1, 3, 4, 6, 7)
DIMMER_VALUES = (0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15, 16)
_CHANNEL_KEY = re.compile(r"(?:[LFG][1-9]\d*|C\d+|MDL(?:[1-9]\d*)?)\Z", re.ASCII)


def parse_lock_battery(raw: Any) -> tuple[int | None, str]:
    """Decode BAT like the Android lock screen, excluding command responses."""
    if isinstance(raw, bool):
        return None, str(raw)
    try:
        value = int(str(raw).strip())
    except (ValueError, TypeError):
        return None, str(raw)
    if value == 205:
        return None, "offline"
    if 0 <= value <= 100:
        return value, f"{value}%"
    if 101 <= value <= 201:
        percent = 100 if value == 201 else value - 100
        return percent, f"{percent}% (unregistered)"
    return None, str(value)


def _native_integer(value: Any) -> int | None:
    """Accept native integer states without truncating malformed values."""
    if isinstance(value, bool):
        return None
    text = str(value).strip()
    return int(text) if re.fullmatch(r"\d+", text, re.ASCII) else None


def fan_percentage_to_native(percentage: int) -> int:
    """Map HA's five speed bands to the Android fan command values."""
    percentage = max(0, min(100, int(percentage)))
    return FAN_SPEED_VALUES[(percentage * 5 + 99) // 100]


def fan_native_to_percentage(value: Any) -> int | None:
    """Decode the Android fan states, including status 8's speed-one alias."""
    native = _native_integer(value)
    if native == 8:
        return 20
    if native not in FAN_SPEED_VALUES:
        return None
    return FAN_SPEED_VALUES.index(native) * 20


def dimmer_brightness_to_native(brightness: int) -> int:
    """Map HA brightness to 15 native steps; native value 9 is unused."""
    brightness = max(0, min(255, int(brightness)))
    step = max(1, round(brightness * 15 / 255)) if brightness else 0
    return DIMMER_VALUES[step]


def dimmer_native_to_brightness(value: Any) -> int | None:
    """Decode a native dimmer state without interpreting it as a percent."""
    native = _native_integer(value)
    if native not in DIMMER_VALUES:
        return None
    return DIMMER_VALUES.index(native) * 17


def appliance_channel_key(appliance_id: Any) -> str | None:
    """Reproduce GetIotKey's first-character/final-two-digit channel mapping."""
    text = str(appliance_id or "").strip()
    if len(text) < 2 or not re.fullmatch(r"\d{2}", text[-2:], re.ASCII):
        return None
    tail = int(text[-2:])
    if any(kind in text for kind in ("ML", "RG", "RL")):
        key = "MDL" if tail == 1 else f"MDL{tail - 1}"
    elif "CM" in text:
        key = f"C{tail - 1}"
    else:
        prefix = {"D": "L", "P": "G"}.get(text[0], text[0])
        key = f"{prefix}{tail}"
    return key if _CHANNEL_KEY.fullmatch(key) else None


def resolve_channel_key(channel: Any, appliance_id: Any) -> str | None:
    """Preserve a configured native key, deriving it from the ID only as fallback."""
    key = str(channel or "").strip()
    return key if _CHANNEL_KEY.fullmatch(key) else appliance_channel_key(appliance_id)


def mdl_channel_key(channel: Any, appliance_id: Any) -> str:
    """Resolve an RGB group without routing every RGB entity through primary MDL."""
    key = resolve_channel_key(channel, appliance_id)
    if key is not None and re.fullmatch(r"MDL(?:[1-9]\d*)?", key, re.ASCII):
        return key
    # Legacy SUR MOODLIGHT and rgbData entries stored the category, not a key.
    if key is None and str(channel or "").upper() in {"", "RGB", "MOODLIGHT", "ML", "RG", "RL"}:
        return "MDL"
    raise ValueError("The mood light has no valid native MDL channel; refresh the Zemote configuration")


def curtain_fields(channel: Any, command: str, duration: Any = None) -> dict[str, int | str]:
    """Build one atomic Cn/Dn command, using the configured native duration."""
    key = str(channel or "")
    if not re.fullmatch(r"C\d+", key, re.ASCII):
        raise ValueError("The curtain has no valid native Cn channel; refresh the Zemote configuration")
    if command not in {"open", "close", "stop"}:
        raise ValueError("Unsupported curtain command")
    duration_key = f"D{key[1:]}"
    if command == "stop":
        return {key: 0, duration_key: "000"}
    native_duration = _native_integer(duration)
    if native_duration is None or not 1 <= native_duration <= 999:
        raise ValueError("The curtain needs its configured Zemote duration (1–999); refresh the integration")
    return {key: 1 if command == "open" else 2, duration_key: f"{native_duration:03d}"}


def format_mdl(rgb: tuple[int, int, int]) -> str:
    """Format an RGB tuple as Zemote's zero-padded MDL payload."""
    r, g, b = (max(0, min(255, int(value))) for value in rgb)
    return f"{r:03d},{g:03d},{b:03d}"


def parse_mdl(value: Any) -> tuple[int, int, int] | None:
    """Parse an MDL value into an RGB tuple."""
    try:
        parts = str(value).split(",")
        if len(parts) != 3:
            return None
        rgb = tuple(int(part) for part in parts)
    except (TypeError, ValueError):
        return None
    if any(channel < 0 or channel > 255 for channel in rgb):
        return None
    return rgb  # type: ignore[return-value]


def scale_rgb_to_brightness(
    rgb: tuple[int, int, int],
    brightness: int,
    *,
    fallback: tuple[int, int, int] = _DEFAULT_RGB,
) -> tuple[int, int, int]:
    """Scale RGB so its brightest channel matches HA brightness exactly."""
    target = max(0, min(255, int(brightness)))
    if target == 0:
        return (0, 0, 0)

    base = tuple(max(0, min(255, int(value))) for value in rgb)
    peak = max(base)
    if peak == 0:
        base = fallback
        peak = max(base)

    scale = target / peak
    scaled = tuple(max(0, min(255, round(value * scale))) for value in base)
    return scaled  # type: ignore[return-value]


def ac_params_key(appliance_id: Any) -> str | None:
    """Return the ACParams key used by the Android app for an appliance ID."""
    text = str(appliance_id or "").strip()
    if len(text) < 2 or not text[-2:].isdigit():
        return None
    return f"ACParams{int(text[-2:])}"


def parse_ac_params(value: Any) -> tuple[bool, int, int, bool] | None:
    """Parse Zemote ACParams as (power, temperature, fan, swing)."""
    text = str(value or "").strip()
    if len(text) != 5 or not text.isdigit() or text[0] not in "01":
        return None
    power = text[0] == "1"
    temperature = int(text[1:3])
    fan = int(text[3])
    swing = text[4] == "1"
    return power, temperature, fan, swing


def cover_is_closed(value: Any) -> bool | None:
    """Translate a Zemote curtain state without treating STOP as open."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text == "close":
        return True
    if text == "open":
        return False
    return None


def shadow_field_is_fresh(
    message_timestamp: Any,
    field_timestamp: Any,
    *,
    previous_timestamp: Any = None,
    max_age_seconds: int = 15,
) -> bool:
    """Return whether a reported shadow field was updated by this live message.

    AWS Thing Shadow update responses can include the entire persisted reported
    document.  The top-level timestamp therefore being current is not enough to
    prove a particular field changed now.  Its metadata timestamp must also be
    recent and newer than the last field timestamp we processed.
    """
    try:
        message_ts = float(message_timestamp)
        field_ts = float(field_timestamp)
    except (TypeError, ValueError):
        return False

    age = message_ts - field_ts
    if age < 0 or age > max(0, int(max_age_seconds)):
        return False

    if previous_timestamp is not None:
        try:
            if field_ts <= float(previous_timestamp):
                return False
        except (TypeError, ValueError):
            pass

    return True
