"""Zemote switch platform — wired switches, non-AC IR remotes and lock settings."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED, STATE_OFF, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, SIGNAL_STATE_UPDATED
from .ir import build_ir_code, ir_channel_prefix
from .remote import fetch_remote_profile, find_power_command
from .protocol import resolve_channel_key
from .shadow import fetch_reported_shadow

_LOGGER = logging.getLogger(__name__)

VACATION_RESPONSE_TIMEOUT_SECS = 30
_UAT_TERMINAL_ERRORS = {
    "002": "access denied",
    "013": "device ID not matched",
    "015": "timeout",
    "024": "invalid command",
    "205": "lock is offline",
    "206": "vacation mode blocks operation",
}


def _vacation_from_set(value: Any) -> bool | None:
    """Decode the vacation bit from Zemote's SET response."""
    text = str(value or "").strip().upper()
    if not text:
        return None
    if text.startswith("U"):
        # Native SET is U + passage + vacation + volume. The volume can also
        # be 0 or 1, so taking the final binary digit reads the wrong setting.
        return text[2] == "1" if len(text) >= 3 and text[2] in "01" else None
    digits = [char for char in text if char.isdigit()]
    if len(digits) >= 2 and digits[1] in "01":
        return bool(int(digits[1]))
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    switches: list[SwitchEntity] = []
    for device in hub.devices:
        if (
            str(device.get("channelKey", "")).strip().upper() == "AC"
            and device.get("surBrand") and device.get("surCodeset")
        ):
            switches.append(ZemoteACPowerSwitch(hub, device))
            continue
        if device.get("platform") == "switch":
            if str(device.get("channelKey", "")).upper().replace("_", " ") != "AC":
                switches.append(ZemoteSwitch(hub, device))
        if device.get("platform") == "lock":
            switches.append(ZemoteLockVacationSwitch(hub, device))
    async_add_entities(switches, True)


class ZemoteACPowerSwitch(SwitchEntity):
    """On/off companion that delegates to the AC's existing climate entity."""

    _attr_has_entity_name = True
    _attr_name = "Power"
    _attr_icon = "mdi:power"
    _attr_should_poll = False

    def __init__(self, hub: Any, device: dict) -> None:
        self._climate_unique_id = f"zemote_{device['applianceId']}_climate"
        self._last_entity_id: str | None = None
        self._attr_unique_id = f"zemote_{device['applianceId']}_power"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device["applianceId"])})

    def _climate_entity_id(self) -> str | None:
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "climate", DOMAIN, self._climate_unique_id
        )
        if entity_id is not None:
            self._last_entity_id = entity_id
        return entity_id

    def _climate_state(self):
        entity_id = self._climate_entity_id()
        return self.hass.states.get(entity_id) if entity_id else None

    @property
    def available(self) -> bool:
        state = self._climate_state()
        return state is not None and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)

    @property
    def is_on(self) -> bool | None:
        state = self._climate_state()
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        return state.state != STATE_OFF

    async def _set_power(self, enabled: bool) -> None:
        entity_id = self._climate_entity_id()
        if entity_id is None or not self.available:
            raise HomeAssistantError("AC controls are unavailable; wait for the Zemote climate entity to load")
        await self.hass.services.async_call(
            "climate", "turn_on" if enabled else "turn_off",
            {"entity_id": entity_id}, blocking=True, context=self._context,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_power(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_power(False)

    async def async_added_to_hass(self) -> None:
        # Resolve by unique ID at event time: platforms can register in either
        # order, and users can rename the climate entity after setup.
        self.async_on_remove(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._handle_climate_state))

    @callback
    def _handle_climate_state(self, event: Any) -> None:
        previous_id = self._last_entity_id
        entity_id = self._climate_entity_id()
        changed_id = event.data.get("entity_id")
        if changed_id and changed_id in (entity_id, previous_id):
            self.async_write_ha_state()


class ZemoteSwitch(SwitchEntity):
    """Represents a Zemote wired switch channel or non-AC SUR remote."""

    _attr_has_entity_name = True

    def __init__(self, hub: Any, device: dict) -> None:
        self._hub = hub
        self._device = device
        self._serial = device["serialNumber"]
        self._channel = device["channelKey"]
        self._sur_type = device.get("channelKey", "")
        self._sur_brand = device.get("surBrand", "") or ""
        self._sur_codeset = device.get("surCodeset", "") or ""
        self._is_sur = bool(self._sur_brand and self._sur_codeset)
        if not self._is_sur:
            self._channel = resolve_channel_key(
                self._channel, device.get("applianceId")
            ) or self._channel
        self._optimistic_on = False
        self._profile: dict[str, Any] | None = None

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
    def is_on(self) -> bool:
        if self._is_sur:
            return self._optimistic_on
        val = self._hub.get_channel_state(self._serial, self._channel)
        try:
            return int(val) > 0
        except (TypeError, ValueError):
            return False

    async def _load_profile(self) -> dict[str, Any] | None:
        if self._profile is not None:
            return self._profile
        try:
            self._profile = await self.hass.async_add_executor_job(
                fetch_remote_profile,
                self._hub.entry.data.get("identity_id", ""),
                self._sur_type,
                self._sur_brand,
                self._sur_codeset,
            )
        except Exception as err:
            _LOGGER.error("Zemote IR %s: remote profile load failed: %s", self._serial, err)
            return None
        return self._profile

    async def _send_ir_power(self, turn_on: bool) -> bool:
        profile = await self._load_profile()
        if not profile:
            return False
        command = find_power_command(profile["commands"], turn_on)
        if not command:
            _LOGGER.error(
                "Zemote IR %s: no %s power command for %s/%s",
                self._serial,
                "ON" if turn_on else "OFF",
                self._sur_brand,
                self._sur_codeset,
            )
            return False
        try:
            code = build_ir_code(command, ir_channel_prefix(self._device))
        except ValueError as err:
            _LOGGER.error("Zemote IR %s: invalid power frame: %s", self._serial, err)
            return False
        return self._hub.publish(self._serial, {"code": code})

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._is_sur:
            if await self._send_ir_power(True):
                self._optimistic_on = True
                self.async_write_ha_state()
        else:
            if not self._hub.set_channel(self._serial, self._channel, 1):
                raise HomeAssistantError(
                    "Switch command could not be sent because the Zemote MQTT connection is unavailable."
                )

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._is_sur:
            if await self._send_ir_power(False):
                self._optimistic_on = False
                self.async_write_ha_state()
        else:
            if not self._hub.set_channel(self._serial, self._channel, 0):
                raise HomeAssistantError(
                    "Switch command could not be sent because the Zemote MQTT connection is unavailable."
                )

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
        if not self._is_sur and self._channel in reported:
            self.async_write_ha_state()


class ZemoteLockVacationSwitch(SwitchEntity):
    """Vacation mode for a Zemote smart lock.

    State is changed only after a SET response confirms the lock accepted the
    setting. UAT failures leave the previous confirmed state intact.
    """

    _attr_has_entity_name = True
    _attr_name = "Vacation Mode"
    _attr_icon = "mdi:airplane"

    def __init__(self, hub: Any, device: dict[str, Any]) -> None:
        self._hub = hub
        self._serial = device["serialNumber"]
        self._device_id = device.get("deviceId") or ""
        self._identity_id = hub.entry.data.get("identity_id", "")
        self._confirmed: bool | None = None
        self._pending_target: bool | None = None
        self._pending_cancel = None
        self._attr_unique_id = f"zemote_{device['applianceId']}_vacation_mode"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._serial)})

    @property
    def is_on(self) -> bool:
        value = _vacation_from_set(
            self._hub.device_states.get(self._serial, {}).get("SET")
        )
        if value is not None:
            return value
        return bool(self._confirmed)

    async def _set_vacation(self, enabled: bool) -> None:
        if not self._device_id:
            raise HomeAssistantError(
                "Vacation mode unavailable: no registered Zemote device ID was found."
            )
        if self._pending_target is not None:
            raise HomeAssistantError(
                "Vacation mode update already in progress; wait for the lock response."
            )

        value = "1" if enabled else "0"
        uat = f"{self._device_id}<7,0,2,000>[{value}]"

        self._pending_target = enabled
        self._schedule_pending_timeout()
        if not self._hub.publish(self._serial, {"UAT": uat}):
            self._clear_pending()
            raise HomeAssistantError(
                "Vacation mode could not be sent because the Zemote MQTT connection is unavailable."
            )

        _LOGGER.info(
            "Zemote lock %s: requested vacation mode %s; waiting for SET confirmation",
            self._serial,
            "ON" if enabled else "OFF",
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_vacation(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_vacation(False)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_STATE_UPDATED}_{self._serial}",
                self._handle_update,
            )
        )
        try:
            reported = await self.hass.async_add_executor_job(
                fetch_reported_shadow, self._identity_id, self._serial
            )
            parsed = _vacation_from_set(reported.get("SET"))
            if parsed is not None:
                self._confirmed = parsed
                self.async_write_ha_state()
        except Exception as err:
            _LOGGER.warning(
                "Zemote lock %s: vacation shadow read failed: %s",
                self._serial,
                err,
            )

    @callback
    def _handle_update(self, reported: dict) -> None:
        changed = False

        if "UAT" in reported and self._pending_target is not None:
            uat = str(reported["UAT"]).strip()
            if uat in _UAT_TERMINAL_ERRORS:
                _LOGGER.warning(
                    "Zemote lock %s: vacation update rejected UAT=%s (%s)",
                    self._serial,
                    uat,
                    _UAT_TERMINAL_ERRORS[uat],
                )
                self._clear_pending()
                changed = True
            elif uat == "008":
                _LOGGER.debug(
                    "Zemote lock %s: vacation update UAT=008; still waiting for SET",
                    self._serial,
                )

        if "SET" in reported:
            parsed = _vacation_from_set(reported["SET"])
            if parsed is not None:
                self._confirmed = parsed
                if self._pending_target is not None:
                    requested = self._pending_target
                    self._clear_pending()
                    if parsed != requested:
                        _LOGGER.warning(
                            "Zemote lock %s: vacation SET confirmed %s but requested %s",
                            self._serial,
                            parsed,
                            requested,
                        )
                changed = True

        if changed:
            self.async_write_ha_state()

    def _schedule_pending_timeout(self) -> None:
        self._cancel_pending_timeout()
        self._pending_cancel = async_call_later(
            self.hass,
            VACATION_RESPONSE_TIMEOUT_SECS,
            self._pending_timed_out,
        )

    @callback
    def _pending_timed_out(self, _now: Any) -> None:
        self._pending_cancel = None
        if self._pending_target is None:
            return
        requested = self._pending_target
        self._pending_target = None
        _LOGGER.warning(
            "Zemote lock %s: vacation mode %s request timed out without SET confirmation",
            self._serial,
            "ON" if requested else "OFF",
        )
        self.async_write_ha_state()

    def _cancel_pending_timeout(self) -> None:
        if self._pending_cancel is not None:
            self._pending_cancel()
            self._pending_cancel = None

    def _clear_pending(self) -> None:
        self._cancel_pending_timeout()
        self._pending_target = None

    async def async_will_remove_from_hass(self) -> None:
        self._clear_pending()
