"""Zemote light platform — normal lights and MDL-based RGB lights."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_STATE_UPDATED
from .protocol import (
    dimmer_brightness_to_native,
    dimmer_native_to_brightness,
    format_mdl,
    mdl_channel_key,
    parse_mdl,
    resolve_channel_key,
    scale_rgb_to_brightness,
)

_LOGGER = logging.getLogger(__name__)

_DEFAULT_RGB: tuple[int, int, int] = (127, 127, 127)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    entities: list[LightEntity] = []

    for device in hub.devices:
        platform = device.get("platform")
        if platform == "moodlight" or (platform == "light" and device.get("isRgb")):
            # rgbData and SUR MOODLIGHT both use the same MDL=RRR,GGG,BBB
            # protocol in the Android app. Keep the isRgb fallback so an older
            # stored config entry still exposes RGB correctly if a cloud refresh
            # is temporarily unavailable during startup.
            entities.append(ZemoteMoodlight(hub, device))
        elif platform == "light":
            entities.append(ZemoteLight(hub, device))

    async_add_entities(entities, True)


class ZemoteLight(LightEntity):
    """On/off or dimmable light channel."""

    _attr_has_entity_name = False

    def __init__(self, hub: Any, device: dict) -> None:
        self._hub = hub
        self._device = device
        self._serial = device["serialNumber"]
        self._channel = resolve_channel_key(device.get("channelKey"), device["applianceId"]) or device.get("channelKey", "")

        self._attr_unique_id = f"zemote_{device['applianceId']}"
        self._attr_name = device.get("name")

        if device.get("dimmable", False):
            self._attr_color_mode = ColorMode.BRIGHTNESS
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        else:
            self._attr_color_mode = ColorMode.ONOFF
            self._attr_supported_color_modes = {ColorMode.ONOFF}

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device["applianceId"])},
            name=device.get("name"),
            manufacturer="Zemote",
            model=device.get("serialNumber"),
            serial_number=device.get("serialNumber"),
            suggested_area=device.get("roomName") or None,
        )

    @property
    def is_on(self) -> bool | None:
        val = self._hub.get_channel_state(self._serial, self._channel)
        if self._attr_color_mode == ColorMode.BRIGHTNESS:
            brightness = dimmer_native_to_brightness(val)
            return None if brightness is None else brightness > 0
        text = str(val).strip()
        return text == "1" if text in {"0", "1"} else None

    @property
    def brightness(self) -> int | None:
        if self._attr_color_mode != ColorMode.BRIGHTNESS:
            return None
        val = self._hub.get_channel_state(self._serial, self._channel)
        return dimmer_native_to_brightness(val)

    async def async_turn_on(self, **kwargs: Any) -> None:
        value = 1
        if self._attr_color_mode == ColorMode.BRIGHTNESS and ATTR_BRIGHTNESS in kwargs:
            value = dimmer_brightness_to_native(kwargs[ATTR_BRIGHTNESS])
        if not self._hub.set_channel(self._serial, self._channel, value):
            raise HomeAssistantError("Zemote could not queue the light command; the cloud connection is unavailable")

    async def async_turn_off(self, **kwargs: Any) -> None:
        if not self._hub.set_channel(self._serial, self._channel, 0):
            raise HomeAssistantError("Zemote could not queue the light command; the cloud connection is unavailable")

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


class ZemoteMoodlight(LightEntity):
    """MDL-based Zemote RGB light."""

    _attr_has_entity_name = False
    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB}

    def __init__(self, hub: Any, device: dict) -> None:
        self._hub = hub
        self._serial = device["serialNumber"]
        self._channel = mdl_channel_key(device.get("channelKey"), device["applianceId"])

        self._attr_unique_id = f"zemote_{device['applianceId']}"
        self._attr_name = device.get("name", "MOODlight")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device["applianceId"])},
            name=device.get("name", "MOODlight"),
            manufacturer="Zemote",
            model=device.get("serialNumber"),
            serial_number=device.get("serialNumber"),
            suggested_area=device.get("roomName") or None,
        )

        self._rgb: tuple[int, int, int] = _DEFAULT_RGB
        self._on = False

        # Startup PINGs may have populated the hub before entities are created.
        # Seed from that state instead of always appearing OFF until the next
        # unsolicited MDL update arrives.
        existing = parse_mdl(hub.device_states.get(self._serial, {}).get(self._channel))
        if existing is not None:
            if existing == (0, 0, 0):
                self._on = False
            else:
                self._rgb = existing
                self._on = True

    @property
    def is_on(self) -> bool:
        return self._on

    @property
    def rgb_color(self) -> tuple[int, int, int]:
        return self._rgb

    @property
    def brightness(self) -> int:
        # HA expects an off light to remember its previous brightness so a
        # later turn_on can restore it.
        return max(self._rgb)

    async def async_turn_on(self, **kwargs: Any) -> None:
        rgb = self._rgb

        requested_rgb = kwargs.get(ATTR_RGB_COLOR)
        if requested_rgb is not None:
            rgb = tuple(int(value) for value in requested_rgb)

        if ATTR_BRIGHTNESS in kwargs:
            target = int(kwargs[ATTR_BRIGHTNESS])
            rgb = scale_rgb_to_brightness(rgb, target, fallback=_DEFAULT_RGB)
            if rgb == (0, 0, 0):
                await self.async_turn_off()
                return

        rgb = tuple(max(0, min(255, int(value))) for value in rgb)
        if rgb == (0, 0, 0):
            rgb = _DEFAULT_RGB

        if not self._hub.set_channel(self._serial, self._channel, format_mdl(rgb)):
            raise HomeAssistantError("Zemote could not queue the mood-light command; the cloud connection is unavailable")
        self._rgb = rgb  # type: ignore[assignment]
        self._on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        if not self._hub.set_channel(self._serial, self._channel, "000,000,000"):
            raise HomeAssistantError("Zemote could not queue the mood-light command; the cloud connection is unavailable")
        self._on = False
        self.async_write_ha_state()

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
        mdl = reported.get(self._channel)
        if mdl is None:
            return
        parsed = parse_mdl(mdl)
        if parsed is None:
            _LOGGER.warning("Zemote RGB light: bad MDL value %r", mdl)
            return
        if parsed == (0, 0, 0):
            # Preserve the last non-zero RGB for the next turn_on.
            self._on = False
        else:
            self._on = True
            self._rgb = parsed
        self.async_write_ha_state()
