"""Zemote fan platform — native F1/F2 channels with five speed steps."""
from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_STATE_UPDATED
from .protocol import FAN_SPEED_VALUES, fan_native_to_percentage, fan_percentage_to_native, resolve_channel_key

SPEED_STEPS = FAN_SPEED_VALUES[1:]
NUM_SPEEDS = len(SPEED_STEPS)


def _pct_to_speed(percentage: int) -> int:
    return fan_percentage_to_native(percentage)


def _speed_to_pct(speed: int) -> int | None:
    return fan_native_to_percentage(speed)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    fans = [ZemoteFan(hub, device) for device in hub.devices if device["platform"] == "fan"]
    async_add_entities(fans, True)


class ZemoteFan(FanEntity):
    """Represents a Zemote fan with the Android app's five native speeds."""

    _enable_turn_on_off_backwards_compat = False
    _attr_has_entity_name = True

    def __init__(self, hub: Any, device: dict) -> None:
        self._hub = hub
        self._device = device
        self._serial = device["serialNumber"]
        self._channel = resolve_channel_key(device.get("channelKey"), device["applianceId"]) or device.get("channelKey", "")

        self._attr_unique_id = f"zemote_{device['applianceId']}"
        self._attr_supported_features = (
            FanEntityFeature.SET_SPEED
            | FanEntityFeature.TURN_ON
            | FanEntityFeature.TURN_OFF
        )
        self._attr_speed_count = NUM_SPEEDS
        self._attr_name = None

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device["applianceId"])},
            name=device["name"],
            manufacturer="Zemote",
            model=device.get("serialNumber"),
            serial_number=device.get("serialNumber"),
            suggested_area=device.get("roomName") or None,
        )

    @property
    def is_on(self) -> bool | None:
        val = self._hub.get_channel_state(self._serial, self._channel)
        percentage = fan_native_to_percentage(val)
        return None if percentage is None else percentage > 0

    @property
    def percentage(self) -> int | None:
        val = self._hub.get_channel_state(self._serial, self._channel)
        try:
            return _speed_to_pct(int(val))
        except (TypeError, ValueError):
            return None

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        if percentage is not None and percentage <= 0:
            await self.async_turn_off()
            return
        speed = _pct_to_speed(percentage) if percentage is not None else 1
        if not self._hub.set_channel(self._serial, self._channel, speed):
            raise HomeAssistantError("Zemote could not queue the fan command; the cloud connection is unavailable")

    async def async_turn_off(self, **kwargs: Any) -> None:
        if not self._hub.set_channel(self._serial, self._channel, 0):
            raise HomeAssistantError("Zemote could not queue the fan command; the cloud connection is unavailable")

    async def async_set_percentage(self, percentage: int) -> None:
        if percentage == 0:
            await self.async_turn_off()
            return
        if not self._hub.set_channel(self._serial, self._channel, _pct_to_speed(percentage)):
            raise HomeAssistantError("Zemote could not queue the fan command; the cloud connection is unavailable")

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_STATE_UPDATED}_{self._serial}",
                self._handle_update,
            )
        )

    @callback
    def _handle_update(self, reported: dict) -> None:
        if self._channel in reported:
            self.async_write_ha_state()
