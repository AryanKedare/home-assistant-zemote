"""Zemote AC climate platform.

AC remotes are stateful: the IR frame represents temperature/fan/swing state,
so Home Assistant selects a matching database row and then follows the module's
ACParams feedback for the confirmed state.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_STATE_UPDATED
from .ir import (
    ac_fan_modes,
    ac_lookup_fan,
    ac_lookup_power,
    ac_lookup_swing,
    ac_lookup_temperature,
    ac_temperatures,
    ac_target_temperature,
    build_ir_code,
    ir_channel_prefix,
)
from .protocol import ac_params_key, parse_ac_params
from .remote import fetch_remote_profile

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    devices = []
    for device in hub.devices:
        sur_type = str(device.get("channelKey", "")).upper().replace("_", " ")
        if sur_type == "AC" and device.get("surBrand") and device.get("surCodeset"):
            devices.append(ZemoteACClimate(hub, device))
    async_add_entities(devices, True)


class ZemoteACClimate(ClimateEntity):
    """A Zemote IR-controlled air conditioner."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = True
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = 16.0
    _attr_max_temp = 30.0
    _attr_target_temperature_step = 1.0
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.COOL]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.SWING_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    # Pre-2026.11 HA reads the old properties. Define adapters only on that
    # API; modern HA must not see deprecated overrides or attribute accesses.
    if not hasattr(ClimateEntity, "native_temperature_unit"):
        @property
        def temperature_unit(self) -> str:
            return self._attr_native_temperature_unit

        @property
        def target_temperature(self) -> float | None:
            return self._attr_native_target_temperature

    def __init__(self, hub: Any, device: dict[str, Any]) -> None:
        self._hub = hub
        self._device = device
        self._serial = device["serialNumber"]
        self._identity_id = hub.entry.data.get("identity_id", "")
        self._commands: list[dict[str, Any]] = []
        self._ac_params_key = ac_params_key(device.get("applianceId"))

        self._attr_unique_id = f"zemote_{device['applianceId']}_climate"
        self._attr_hvac_mode = HVACMode.OFF
        self._attr_native_target_temperature = 22.0
        self._attr_fan_mode = "AUTO"
        self._attr_swing_mode = "off"
        self._attr_fan_modes = ["AUTO"]
        self._attr_swing_modes = ["off", "on"]
        self._attr_available = False

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device["applianceId"])},
            name=device["name"],
            manufacturer="Zemote",
            model=f"{device.get('surBrand', 'AC')} {device.get('surCodeset', '')}".strip(),
            serial_number=device.get("serialNumber"),
            suggested_area=device.get("roomName") or None,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_STATE_UPDATED}_{self._serial}",
                self._handle_update,
            )
        )
        await self._ensure_profile()

        if self._ac_params_key:
            existing = self._hub.device_states.get(self._serial, {}).get(self._ac_params_key)
            if existing is not None:
                self._apply_ac_params(existing)
        self.async_write_ha_state()

    async def _load_profile(self) -> None:
        """Refresh attributes without writing state before entity registration."""
        try:
            profile = await self.hass.async_add_executor_job(
                fetch_remote_profile,
                self._identity_id,
                "AC",
                self._device.get("surBrand", ""),
                self._device.get("surCodeset", ""),
            )
            self._commands = profile["commands"]
            temps = [
                temp for temp in ac_temperatures(self._commands)
                if self._attr_min_temp <= temp <= self._attr_max_temp
            ]
            fans = ac_fan_modes(self._commands)
            if temps:
                if self._attr_native_target_temperature not in temps:
                    self._attr_native_target_temperature = temps[0]
            if fans:
                self._attr_fan_modes = fans
                if self._attr_fan_mode not in fans:
                    self._attr_fan_mode = fans[0]
            self._attr_available = bool(self._commands)
        except Exception as err:
            _LOGGER.error("Zemote AC %s: could not load remote profile: %s", self._serial, err)
            self._attr_available = False

    async def _ensure_profile(self) -> bool:
        """Retry a failed startup fetch when the user next controls the AC."""
        if not self._commands:
            await self._load_profile()
        return bool(self._commands)

    async def async_update(self) -> None:
        """Recover unavailable entities even when HA blocks their services."""
        await self._ensure_profile()

    def _send(self, command: dict[str, Any] | None, description: str) -> bool:
        if not command:
            _LOGGER.error("Zemote AC %s: no IR frame for %s", self._serial, description)
            return False
        try:
            code = build_ir_code(command, ir_channel_prefix(self._device))
        except ValueError as err:
            _LOGGER.error("Zemote AC %s: invalid IR frame for %s: %s", self._serial, description, err)
            return False
        if not self._hub.publish(self._serial, {"code": code}):
            _LOGGER.warning("Zemote AC %s: MQTT unavailable while sending %s", self._serial, description)
            return False
        _LOGGER.info("Zemote AC %s: sent %s", self._serial, description)
        return True

    async def async_turn_on(self) -> None:
        if not await self._ensure_profile():
            return
        command = ac_lookup_power(self._commands, True, self._attr_native_target_temperature)
        if self._send(command, "power on"):
            self._attr_hvac_mode = HVACMode.COOL
            self.async_write_ha_state()

    async def async_turn_off(self) -> None:
        if not await self._ensure_profile():
            return
        command = ac_lookup_power(self._commands, False, self._attr_native_target_temperature)
        if self._send(command, "power off"):
            self._attr_hvac_mode = HVACMode.OFF
            self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
        else:
            await self.async_turn_on()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        value = kwargs.get(ATTR_TEMPERATURE)
        if value is None:
            return
        try:
            temperature = ac_target_temperature(value, self._attr_min_temp, self._attr_max_temp)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        if not await self._ensure_profile():
            return
        command = ac_lookup_temperature(
            self._commands,
            temperature,
            self._attr_swing_mode == "on",
            self._attr_fan_mode or "AUTO",
        )
        if self._send(command, f"temperature {temperature:g} C"):
            self._attr_native_target_temperature = temperature
            self._attr_hvac_mode = HVACMode.COOL
            self.async_write_ha_state()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        if not await self._ensure_profile():
            return
        temperature = self._attr_native_target_temperature or self._attr_min_temp or 22.0
        command = ac_lookup_fan(
            self._commands,
            float(temperature),
            self._attr_swing_mode == "on",
            fan_mode,
        )
        if self._send(command, f"fan {fan_mode}"):
            self._attr_fan_mode = fan_mode
            self._attr_hvac_mode = HVACMode.COOL
            self.async_write_ha_state()

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        if not await self._ensure_profile():
            return
        swing_on = swing_mode.lower() == "on"
        temperature = self._attr_native_target_temperature or self._attr_min_temp or 22.0
        command = ac_lookup_swing(
            self._commands,
            float(temperature),
            swing_on,
            self._attr_fan_mode or "AUTO",
        )
        if self._send(command, f"swing {swing_mode}"):
            self._attr_swing_mode = "on" if swing_on else "off"
            self._attr_hvac_mode = HVACMode.COOL
            self.async_write_ha_state()

    def _apply_ac_params(self, raw: Any) -> bool:
        """Apply Android-format ACParams: power + 2-digit temp + fan + swing."""
        parsed = parse_ac_params(raw)
        if parsed is None:
            _LOGGER.debug(
                "Zemote AC %s: ignoring invalid %s=%r",
                self._serial,
                self._ac_params_key,
                raw,
            )
            return False

        power, temperature, fan, swing = parsed
        self._attr_hvac_mode = HVACMode.COOL if power else HVACMode.OFF

        min_temp = getattr(self, "_attr_min_temp", None)
        max_temp = getattr(self, "_attr_max_temp", None)
        if (
            (min_temp is None or temperature >= min_temp)
            and (max_temp is None or temperature <= max_temp)
        ):
            self._attr_native_target_temperature = float(temperature)

        fan_candidate = "AUTO" if fan == 0 and "AUTO" in self._attr_fan_modes else str(fan)
        if fan_candidate in self._attr_fan_modes:
            self._attr_fan_mode = fan_candidate

        self._attr_swing_mode = "on" if swing else "off"
        return True

    @callback
    def _handle_update(self, reported: dict) -> None:
        if not self._ac_params_key or self._ac_params_key not in reported:
            return
        if self._apply_ac_params(reported[self._ac_params_key]):
            self.async_write_ha_state()
