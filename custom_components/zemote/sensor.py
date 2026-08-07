"""Zemote sensor platform — smart-lock battery percentage."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_STATE_UPDATED
from .shadow import fetch_reported_shadow

_LOGGER = logging.getLogger(__name__)


def _parse_bat(raw: Any) -> tuple[int | None, str]:
    try:
        b = int(raw)
    except (ValueError, TypeError):
        return None, str(raw)
    if b == 205:
        return None, "offline"
    if b <= 100:
        pct = max(0, b)
        return pct, f"{pct}%"
    if b <= 201:
        pct = max(0, min(100, b - 100))
        return pct, f"{pct}% (unregistered)"
    return None, str(b)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [ZemoteLockBattery(hub, d) for d in hub.devices if d.get("platform") == "lock"],
        True,
    )


class ZemoteLockBattery(SensorEntity):
    """Battery percentage sensor for a Zemote smart lock."""

    _attr_has_entity_name = True
    _attr_name = "Battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, hub: Any, device: dict) -> None:
        self._hub = hub
        self._serial = device["serialNumber"]
        self._identity_id = hub.entry.data.get("identity_id", "")
        self._attr_unique_id = f"zemote_{device['applianceId']}_battery"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._serial)})
        self._pct: int | None = None
        self._display: str | None = None

        existing = hub.device_states.get(self._serial, {})
        if "BAT" in existing:
            self._pct, self._display = _parse_bat(existing["BAT"])

    @property
    def native_value(self) -> int | None:
        return self._pct

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"battery_status": self._display} if self._display is not None else {}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_STATE_UPDATED}_{self._serial}",
                self._handle_update,
            )
        )
        # Fetch metadata directly via IoT Data. Do not publish shadow/get over the
        # shared MQTT dispatcher because lock shadows can contain a persisted NLK.
        try:
            reported = await self.hass.async_add_executor_job(
                fetch_reported_shadow, self._identity_id, self._serial
            )
            if "BAT" in reported:
                self._pct, self._display = _parse_bat(reported["BAT"])
                self.async_write_ha_state()
        except Exception as err:
            _LOGGER.warning("Zemote lock %s: battery shadow read failed: %s", self._serial, err)

    @callback
    def _handle_update(self, reported: dict) -> None:
        if "BAT" not in reported:
            return
        self._pct, self._display = _parse_bat(reported["BAT"])
        self.async_write_ha_state()
