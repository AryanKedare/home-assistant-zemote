"""Zemote cover platform — curtain / blind channels."""
from __future__ import annotations

from typing import Any

from homeassistant.components.cover import CoverEntity, CoverEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_STATE_UPDATED
from .protocol import cover_is_closed, curtain_fields, resolve_channel_key


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    covers = [ZemoteCover(hub, device) for device in hub.devices if device["platform"] == "cover"]
    async_add_entities(covers, True)


class ZemoteCover(CoverEntity):
    """Represents a Zemote curtain / blind."""

    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
    )
    _attr_has_entity_name = True

    def __init__(self, hub: Any, device: dict) -> None:
        self._hub = hub
        self._device = device
        self._serial = device["serialNumber"]
        self._channel = resolve_channel_key(device.get("channelKey"), device["applianceId"]) or device.get("channelKey", "")

        self._attr_unique_id = f"zemote_{device['applianceId']}"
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
    def is_closed(self) -> bool | None:
        return cover_is_closed(
            self._hub.get_channel_state(self._serial, self._channel)
        )

    async def async_open_cover(self, **kwargs: Any) -> None:
        self._send_command("open")

    async def async_close_cover(self, **kwargs: Any) -> None:
        self._send_command("close")

    async def async_stop_cover(self, **kwargs: Any) -> None:
        self._send_command("stop")

    def _send_command(self, command: str) -> None:
        try:
            fields = curtain_fields(
                self._channel, command, self._device.get("curtainDuration")
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        # Direction and duration must be one shadow update, as in the APK.
        if not self._hub.publish(self._serial, fields):
            raise HomeAssistantError("Zemote could not queue the curtain command; the cloud connection is unavailable")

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
