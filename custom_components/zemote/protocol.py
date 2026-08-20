"""Pure Zemote protocol helpers shared by entity platforms."""
from __future__ import annotations

from typing import Any

_DEFAULT_RGB = (127, 127, 127)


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
