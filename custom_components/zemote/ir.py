"""Shared Zemote IR protocol helpers.

The Android app stores rawData, rawDataLength and carrier frequency separately
and frames them before publishing to the AWS IoT Thing Shadow.
"""
from __future__ import annotations

import re
from math import floor, isfinite
from typing import Any

_NULLISH = {"", "NA", "NULL", "NONE", "-"}


def ac_target_temperature(value: Any, minimum: float = 16, maximum: float = 30) -> int:
    """Quantize HA/HomeKit requests to native whole-degree AC targets.

    HomeKit may send half degrees or fractional Celsius after Fahrenheit
    conversion. Round first, then validate the target; never send fractions.
    """
    error = (
        f"AC temperature must select a target from {minimum:g} to {maximum:g}°C "
        f"(received {value!r})"
    )
    try:
        temperature = float(value)
    except (TypeError, ValueError, OverflowError) as err:
        raise ValueError(error) from err
    if not isfinite(temperature):
        raise ValueError(error)
    target = floor(temperature + 0.5)
    if not minimum <= target <= maximum:
        raise ValueError(error)
    return target


def normalize_function(value: Any) -> str:
    return " ".join(str(value or "").upper().strip().split())


def clean_value(value: Any) -> str | None:
    text = str(value if value is not None else "").strip()
    if text.upper() in _NULLISH:
        return None
    return text


def normalize_temp(value: Any) -> str | None:
    text = clean_value(value)
    if text is None:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if match:
        number = match.group(0)
        if number.endswith(".0"):
            number = number[:-2]
        return f"temp {number}".lower()
    return text.lower()


def temp_number(value: Any) -> float | None:
    normalized = normalize_temp(value)
    if normalized is None:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", normalized)
    return float(match.group(0)) if match else None


def normalize_fan(value: Any) -> str | None:
    text = clean_value(value)
    if text is None:
        return None
    upper = " ".join(text.upper().split())
    if upper == "AUTO":
        return "FAN AUTO"
    if upper.startswith("FAN"):
        return upper
    if upper.isdigit():
        return f"FAN {upper}"
    return upper


def display_fan(value: Any) -> str | None:
    fan = normalize_fan(value)
    if fan is None:
        return None
    return fan[4:] if fan.startswith("FAN ") else fan


def ir_channel_prefix(device: dict[str, Any]) -> str | None:
    """Resolve the wired IR output like ModuleType and getChannelNumber.

    Master.moduleType encodes WRxx. Legacy WSM/WRM serials are the app's
    fallback when that metadata is absent. Wireless modules need no prefix.
    """
    module_type = str(device.get("moduleType") or "")
    wired = re.search(r"WR([0-9]{2})", module_type)
    serial = str(device.get("serialNumber") or "").lower()
    has_wired = int(wired[1]) > 0 if wired else (
        "wsm" in serial or ("wrm" in serial and len(serial) > 5 and serial[5] in "123456789")
    )
    if not has_wired:
        return None
    appliance_id = str(device.get("applianceId") or "")
    channel = appliance_id[5:7] if len(appliance_id) in (7, 10) else ""
    if not re.fullmatch(r"[0-9]{2}", channel):
        raise ValueError("Wired IR output cannot be determined; reload the Zemote integration")
    return str(int(channel))


def build_ir_code(command: dict[str, Any], channel_prefix: str | None = None) -> str:
    """Build the Android-style IR code frame."""
    raw_data = str(command.get("rawData", "")).strip()
    raw_length = str(command.get("rawDataLength", "")).strip()
    frequency = str(command.get("frequency", "38")).strip() or "38"
    terminator = str(command.get("terminator", "0"))

    if not raw_data:
        raise ValueError("IR command has no rawData")
    if not raw_length:
        raise ValueError("IR command has no rawDataLength")

    frame = f"[#%O{raw_length.zfill(3)}{frequency}]<{raw_data}>{terminator}"
    return f"{channel_prefix}{frame}" if channel_prefix else frame


def command_from_entry(
    item: dict[str, Any],
    entry: dict[str, Any],
    *,
    is_ac: bool = False,
) -> dict[str, Any]:
    return {
        "function": clean_value(entry.get("function")),
        "tempStatus": clean_value(entry.get("tempStatus")),
        "fanStatus": clean_value(entry.get("fanStatus")),
        "rawData": str(entry.get("rawData", "")).strip(),
        "rawDataLength": str(entry.get("rawDataLength", "")).strip(),
        "frequency": str(
            entry.get("frequency")
            or item.get("frequency")
            or item.get("frequencyy")
            or "38"
        ).strip(),
        # The active AC control path in the Android app uses terminator 1.
        "terminator": "1" if is_ac else "0",
    }


def _matches(
    entry: dict[str, Any],
    temp: Any,
    function: str | None,
    fan: Any,
) -> bool:
    return (
        normalize_temp(entry.get("tempStatus")) == normalize_temp(temp)
        and (
            normalize_function(entry.get("function"))
            == (normalize_function(function) if function is not None else "")
            if function is not None
            else clean_value(entry.get("function")) is None
        )
        and normalize_fan(entry.get("fanStatus")) == normalize_fan(fan)
    )


def find_exact(
    entries: list[dict[str, Any]],
    temp: Any,
    function: str | None,
    fan: Any,
) -> dict[str, Any] | None:
    for entry in entries:
        if _matches(entry, temp, function, fan):
            return entry
    return None


def find_function(entries: list[dict[str, Any]], function: str) -> dict[str, Any] | None:
    wanted = normalize_function(function)
    for entry in entries:
        if normalize_function(entry.get("function")) == wanted:
            return entry
    return None


def ac_temperatures(entries: list[dict[str, Any]]) -> list[float]:
    values = {temp_number(entry.get("tempStatus")) for entry in entries}
    return sorted(value for value in values if value is not None)


def ac_fan_modes(entries: list[dict[str, Any]]) -> list[str]:
    modes = {display_fan(entry.get("fanStatus")) for entry in entries}
    modes.discard(None)

    def key(mode: str) -> tuple[int, int | str]:
        if mode == "AUTO":
            return (0, 0)
        return (1, int(mode)) if mode.isdigit() else (2, mode)

    return sorted(modes, key=key)


def ac_lookup_temperature(
    entries: list[dict[str, Any]],
    temperature: float,
    swing_on: bool,
    fan_mode: str,
) -> dict[str, Any] | None:
    swing = "SWING ON" if swing_on else "SWING OFF"
    fan = normalize_fan(fan_mode)
    temp = normalize_temp(temperature)
    for args in ((temp, swing, fan), (temp, None, fan), (temp, None, None)):
        found = find_exact(entries, *args)
        if found:
            return found
    return None


def ac_lookup_fan(
    entries: list[dict[str, Any]],
    temperature: float,
    swing_on: bool,
    fan_mode: str,
) -> dict[str, Any] | None:
    swing = "SWING ON" if swing_on else "SWING OFF"
    fan = normalize_fan(fan_mode)
    temp = normalize_temp(temperature)
    for args in ((temp, swing, fan), (temp, None, fan), (None, None, fan)):
        found = find_exact(entries, *args)
        if found:
            return found
    return None


def ac_lookup_swing(
    entries: list[dict[str, Any]],
    temperature: float,
    swing_on: bool,
    fan_mode: str,
) -> dict[str, Any] | None:
    swing = "SWING ON" if swing_on else "SWING OFF"
    fan = normalize_fan(fan_mode)
    temp = normalize_temp(temperature)
    for args in ((temp, swing, fan), (None, swing, None)):
        found = find_exact(entries, *args)
        if found:
            return found
    return None


def ac_lookup_power(
    entries: list[dict[str, Any]],
    turn_on: bool,
    temperature: float | None,
) -> dict[str, Any] | None:
    if not turn_on:
        return find_function(entries, "AC OFF") or find_function(entries, "POWER OFF")

    found = find_exact(entries, None, "AC ON", None) or find_exact(
        entries, None, "POWER ON", None
    )
    if found:
        return found
    if temperature is not None:
        found = find_exact(entries, normalize_temp(temperature), "SWING OFF", "FAN 1")
        if found:
            return found
    return find_function(entries, "AC ON") or find_function(entries, "POWER ON")
