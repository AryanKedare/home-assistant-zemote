"""Zemote AC climate platform.

AC remotes are stateful: the IR frame represents temperature/fan/swing state,
so Home Assistant must select the matching database row instead of treating
those controls as independent buttons.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .ir import (
    ac_fan_modes,
    ac_lookup_fan,
    ac_lookup_power,
    ac_lookup_swing,
    ac_lookup_temperature,
    ac_temperatures,
    build_ir_code,
)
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
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.COOL]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.SWING_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, hub: Any, device: dict[str, Any]) -> None:
        self._hub = hub
        self._device = device
        self._serial = device["serialNumber"]
        self._identity_id = hub.entry.data.get("identity_id", "")
        self._commands: list[dict[str, Any]] = []

        self._attr_unique_id = f"zemote_{device['applianceId']}_climate"
        self._attr_hvac_mode = HVACMode.OFF
        self._attr_target_temperature = 22.0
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
            via_device=(DOMAIN, self._serial),
        )

    async def async_added_to_hass(self) -> None:
        await self._load_profile()

    async def _load_profile(self) -> None:
        try:
            profile = await self.hass.async_add_executor_job(
                fetch_remote_profile,
                self._identity_id,
                "AC",
                self._device.get("surBrand", ""),
                self._device.get("surCodeset", ""),
            )
            self._commands = profile["commands"]
            temps = ac_temperatures(self._commands)
            fans = ac_fan_modes(self._commands)
            if temps:
                self._attr_min_temp = min(temps)
                self._attr_max_temp = max(temps)
                if self._attr_target_temperature not in temps:
                    self._attr_target_temperature = temps[0]
            if fans:
                self._attr_fan_modes = fans
                if self._attr_fan_mode not in fans:
                    self._attr_fan_mode = fans[0]
            self._attr_available = bool(self._commands)
        except Exception as err:
            _LOGGER.error("Zemote AC %s: could not load remote profile: %s", self._serial, err)
            self._attr_available = False
        self.async_write_ha_state()

    def _send(self, command: dict[str, Any] | None, description: str) -> bool:
        if not command:
            _LOGGER.error("Zemote AC %s: no IR frame for %s", self._serial, description)
            return False
        try:
            code = build_ir_code(command)
        except ValueError as err:
            _LOGGER.error("Zemote AC %s: invalid IR frame for %s: %s", self._serial, description, err)
            return False
        self._hub.publish(self._serial, {"code": code})
        _LOGGER.info("Zemote AC %s: sent %s", self._serial, description)
        return True

    async def async_turn_on(self) -> None:
        command = ac_lookup_power(self._commands, True, self._attr_target_temperature)
        if self._send(command, "power on"):
            self._attr_hvac_mode = HVACMode.COOL
            self.async_write_ha_state()

    async def async_turn_off(self) -> None:
        command = ac_lookup_power(self._commands, False, self._attr_target_temperature)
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
        temperature = float(value)
        command = ac_lookup_temperature(
            self._commands,
            temperature,
            self._attr_swing_mode == "on",
            self._attr_fan_mode or "AUTO",
        )
        if self._send(command, f"temperature {temperature:g} C"):
            self._attr_target_temperature = temperature
            self._attr_hvac_mode = HVACMode.COOL
            self.async_write_ha_state()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        temperature = self._attr_target_temperature or self._attr_min_temp or 22.0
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
        swing_on = swing_mode.lower() == "on"
        temperature = self._attr_target_temperature or self._attr_min_temp or 22.0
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
