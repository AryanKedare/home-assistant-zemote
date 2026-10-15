"""Zemote lock platform — standalone smart lock modules.

Hardware behaviour:
  - Always physically locked by default.
  - NLK=<device_id> temporarily unlocks; hardware auto-relocks after a few seconds.
  - No manual lock command exists.

Security and response correlation:
  - Request-driven unlocks use Home Assistant's already-resolved client address,
    never a raw X-Forwarded-For value.
  - Resolved callers are allowed from HA's directly attached networks or RFC1918/
    private home ranges so routed home VLANs continue to work.
  - HA-issued NLK responses are accepted only while an unlock request is pending.
  - Physical unlock reports are also accepted when AWS shadow metadata proves the
    NLK=203 field itself was updated by the current live update/accepted message.
    Persisted NLK values replayed on startup/reconnect therefore remain ignored.
  - Pending unlock requests expire so an unrelated later NLK cannot satisfy an
    old command.
"""
from __future__ import annotations

import ipaddress
import logging
from math import floor, isfinite
from time import time
from typing import Any

from homeassistant.components.lock import LockEntity, LockEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN, EVENT_LOCK_ACCESS, SIGNAL_STATE_UPDATED
from .protocol import shadow_field_is_fresh

_LOGGER = logging.getLogger(__name__)

AUTO_RELOCK_SECS = 10
UNLOCK_RESPONSE_TIMEOUT_SECS = 20
PHYSICAL_NLK_FRESHNESS_SECS = 15
_SHADOW_CONTEXT_KEY = "__zemote_shadow_context__"

_NLK_CODES: dict[str, str] = {
    "ok": "command accepted",
    "203": "unlocked",
    "002": "access denied — device ID not authorised",
    "205": "lock is offline",
    "013": "device ID not matched",
    "206": "vacation mode ON — unlock blocked",
}

_HOME_PRIVATE_RANGES = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    locks = [ZemoteLock(hub, d) for d in hub.devices if d.get("platform") == "lock"]
    async_add_entities(locks, True)


class ZemoteLock(LockEntity):
    """Zemote smart lock — unlock only, hardware auto-relocks."""

    _attr_has_entity_name = False
    _attr_supported_features = LockEntityFeature(0)

    def __init__(self, hub: Any, device: dict) -> None:
        self._hub = hub
        self._serial: str = device["serialNumber"]

        self._device_id: str | None = device.get("deviceId") or None
        if self._device_id:
            _LOGGER.info("Zemote lock %s: device_id=%s", self._serial, self._device_id)
        else:
            _LOGGER.warning("Zemote lock %s: no device ID — cannot unlock", self._serial)

        self._attr_unique_id = f"zemote_{device['applianceId']}"
        self._attr_name = device["name"]
        room = device.get("roomName") or ""
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device.get("hubName") or self._serial,
            manufacturer="Zemote",
            model=device.get("serialNumber"),
            serial_number=device.get("serialNumber"),
            suggested_area=room or None,
        )

        self._locked: bool = True
        self._relock_cancel = None

        self._battery: str | None = None
        self._battery_pct: int | None = None
        self._rssi: str | None = None
        self._firmware: str | None = None
        self._uptime: str | None = None
        self._vacation: str | None = None
        self._nlk_last: str | None = None

        self._last_unlock_method: str | None = None
        self._last_unlock_user_id: int | None = None
        self._last_unlock_timestamp: str | None = None

        self._unlock_pending: bool = False
        self._unlock_pending_cancel = None
        self._unlock_request_started_at: int | None = None
        self._last_nlk_shadow_timestamp: float | None = None

    @property
    def is_locked(self) -> bool:
        return self._locked

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self._battery is not None:
            attrs["battery"] = self._battery
        if self._rssi is not None:
            attrs["rssi"] = self._rssi
        if self._firmware is not None:
            attrs["firmware"] = self._firmware
        if self._uptime is not None:
            attrs["uptime"] = self._uptime
        if self._vacation is not None:
            attrs["vacation_mode"] = self._vacation
        if self._nlk_last is not None:
            attrs["nlk_last_response"] = self._nlk_last
        if self._device_id:
            attrs["device_id"] = self._device_id
        if self._last_unlock_method is not None:
            attrs["last_unlock_method"] = self._last_unlock_method
        if self._last_unlock_user_id is not None:
            attrs["last_unlock_user_id"] = self._last_unlock_user_id
        if self._last_unlock_timestamp is not None:
            attrs["last_unlock_timestamp"] = self._last_unlock_timestamp
        return attrs

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock the door after enforcing the home-network restriction."""
        if not self._device_id:
            raise HomeAssistantError(
                "Unlock unavailable: no registered Zemote device ID was found. "
                "Reload the integration after registering this device in Zemote."
            )

        if self._unlock_pending:
            raise HomeAssistantError("Unlock already in progress; wait for the lock response.")

        await self._enforce_home_network()

        # AWS field timestamps use whole seconds; accepting the same second is
        # necessary for a fast response, while older cached results stay out.
        self._unlock_request_started_at = floor(time())
        self._unlock_pending = True
        self._schedule_unlock_timeout()
        _LOGGER.info("Zemote lock %s: publishing NLK=%s", self._serial, self._device_id)

        if not self._hub.publish(self._serial, {"NLK": self._device_id}):
            self._clear_unlock_pending()
            raise HomeAssistantError(
                "Unlock could not be sent because the Zemote MQTT connection is unavailable."
            )

        self._attr_changed_by = "Home Assistant"
        self._last_unlock_method = "DEVICE ID"

    async def _enforce_home_network(self) -> None:
        """Raise HomeAssistantError if a request-driven caller is not local."""
        caller_ip_str = self._get_request_ip()

        if caller_ip_str is None:
            _LOGGER.debug(
                "Zemote lock %s: no request origin — allowing internal call",
                self._serial,
            )
            return

        try:
            caller_ip = ipaddress.ip_address(caller_ip_str)
        except ValueError as err:
            _LOGGER.warning(
                "Zemote lock %s: unparseable caller IP %r — blocking",
                self._serial,
                caller_ip_str,
            )
            raise HomeAssistantError(
                f"Unlock blocked: could not parse caller IP ({caller_ip_str!r})"
            ) from err

        if caller_ip.is_loopback:
            return

        local_nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        try:
            from homeassistant.components import network

            adapters = await network.async_get_adapters(self.hass)
            for adapter in adapters:
                for family in ("ipv4", "ipv6"):
                    for item in adapter.get(family, []):
                        try:
                            local_nets.append(
                                ipaddress.ip_network(
                                    f"{item['address']}/{item['network_prefix']}",
                                    strict=False,
                                )
                            )
                        except (ValueError, KeyError):
                            continue
        except Exception as exc:
            _LOGGER.debug(
                "Zemote lock %s: HA adapter lookup unavailable (%s); using private-range check",
                self._serial,
                exc,
            )

        on_attached_network = any(
            caller_ip.version == net.version and caller_ip in net for net in local_nets
        )
        on_private_home_network = any(
            caller_ip.version == net.version and caller_ip in net
            for net in _HOME_PRIVATE_RANGES
        )

        if on_attached_network or on_private_home_network:
            _LOGGER.debug(
                "Zemote lock %s: resolved caller %s is on a local/private home network",
                self._serial,
                caller_ip_str,
            )
            return

        _LOGGER.warning(
            "Zemote lock %s: unlock BLOCKED — resolved caller IP %s is not local",
            self._serial,
            caller_ip_str,
        )
        raise HomeAssistantError(
            f"Unlock blocked: your device ({caller_ip_str}) is not on the home network. "
            "Connect to your home Wi-Fi to unlock the door."
        )

    @staticmethod
    def _get_request_ip() -> str | None:
        """Return Home Assistant's already-resolved client address, if present."""
        try:
            from homeassistant.components.websocket_api.connection import current_connection

            connection = current_connection.get()
            if connection is not None and connection.remote:
                return str(connection.remote)
        except (ImportError, LookupError, AttributeError):
            pass

        try:
            from homeassistant.helpers.http import current_request

            request = current_request.get()
            if request is not None and request.remote:
                return str(request.remote)
        except (ImportError, LookupError, AttributeError):
            pass

        return None

    async def async_lock(self, **kwargs: Any) -> None:
        """Hardware auto-relocks — reset HA state immediately."""
        self._clear_unlock_pending()
        self._cancel_relock()
        self._attr_changed_by = None
        self._locked = True
        self.async_write_ha_state()

    @callback
    def _handle_access_event(self, event: Any) -> None:
        """Apply cloud audit attribution to this lock entity."""
        data = event.data
        if data.get("serial_number") != self._serial:
            return

        actor = str(data.get("actor") or data.get("subject") or "Unknown").strip()
        method = str(data.get("method") or "UNKNOWN").strip()
        if not self._locked:
            self._attr_changed_by = actor or "Unknown"
        self._last_unlock_method = method or "UNKNOWN"
        self._last_unlock_user_id = data.get("lock_user_id")
        self._last_unlock_timestamp = data.get("timestamp")
        self.async_write_ha_state()

    def _shadow_nlk_context(self, reported: dict) -> tuple[Any, Any, str]:
        context = reported.get(_SHADOW_CONTEXT_KEY)
        if not isinstance(context, dict):
            return None, None, ""
        field_timestamps = context.get("field_timestamps")
        field_timestamp = (
            field_timestamps.get("NLK") if isinstance(field_timestamps, dict) else None
        )
        return field_timestamp, context.get("timestamp"), str(context.get("topic") or "")

    def _is_fresh_nlk_response(self, reported: dict) -> bool:
        """Exclude snapshots, persisted fields and already-seen NLK results."""
        field_timestamp, message_timestamp, topic = self._shadow_nlk_context(reported)
        if not topic.endswith("/update/accepted"):
            return False
        try:
            if not isfinite(float(field_timestamp)) or not isfinite(float(message_timestamp)):
                return False
        except (TypeError, ValueError):
            return False

        return shadow_field_is_fresh(
            message_timestamp,
            field_timestamp,
            previous_timestamp=self._last_nlk_shadow_timestamp,
            max_age_seconds=PHYSICAL_NLK_FRESHNESS_SECS,
        )

    def _is_fresh_physical_unlock(self, reported: dict, nlk: str) -> bool:
        """Return True only for a live unsolicited hardware unlock report."""
        # `ok` is deliberately excluded here because Android also writes it
        # when clearing shadow command residue. Physical events require 203.
        return nlk == "203" and self._is_fresh_nlk_response(reported)

    def _is_fresh_pending_unlock_response(self, reported: dict, nlk: str) -> bool:
        if nlk not in _NLK_CODES or self._unlock_request_started_at is None:
            return False
        if not self._is_fresh_nlk_response(reported):
            return False
        field_timestamp, _, _ = self._shadow_nlk_context(reported)
        return float(field_timestamp) >= self._unlock_request_started_at

    def _remember_nlk_timestamp(self, reported: dict) -> None:
        field_timestamp, _, _ = self._shadow_nlk_context(reported)
        try:
            timestamp = float(field_timestamp)
        except (TypeError, ValueError):
            return
        if not isfinite(timestamp):
            return
        if (
            self._last_nlk_shadow_timestamp is None
            or timestamp > self._last_nlk_shadow_timestamp
        ):
            self._last_nlk_shadow_timestamp = timestamp

    @callback
    def _handle_update(self, reported: dict) -> None:
        changed = False

        if "BAT" in reported:
            try:
                b = int(reported["BAT"])
                if b == 205:
                    self._battery = "offline"
                    self._battery_pct = None
                elif b <= 100:
                    self._battery = f"{b}%"
                    self._battery_pct = b
                elif b <= 201:
                    self._battery = f"{b - 100}% (unregistered)"
                    self._battery_pct = b - 100
                else:
                    self._battery = str(b)
                    self._battery_pct = None
            except (ValueError, TypeError):
                self._battery = str(reported["BAT"])
                self._battery_pct = None
            changed = True

        for key, attr in (
            ("RSSI", "_rssi"),
            ("CV", "_firmware"),
            ("ONTIME", "_uptime"),
            ("SET", "_vacation"),
        ):
            if key in reported:
                setattr(self, attr, str(reported[key]))
                changed = True

        if "NLK" in reported:
            nlk = str(reported["NLK"])
            self._nlk_last = nlk
            desc = _NLK_CODES.get(nlk, f"unknown: {nlk}")
            changed = True

            physical_unlock = (
                not self._unlock_pending
                and self._is_fresh_physical_unlock(reported, nlk)
            )
            pending_response = (
                self._unlock_pending
                and self._is_fresh_pending_unlock_response(reported, nlk)
            )
            if nlk in _NLK_CODES:
                self._remember_nlk_timestamp(reported)

            if not pending_response and not physical_unlock:
                _LOGGER.debug(
                    "Zemote lock %s: ignoring unsolicited/stale NLK=%s (%s)",
                    self._serial,
                    nlk,
                    desc,
                )
            else:
                if pending_response:
                    self._clear_unlock_pending()
                    source = "requested"
                else:
                    source = "physical"

                _LOGGER.info(
                    "Zemote lock %s NLK=%s (%s, %s unlock)",
                    self._serial,
                    nlk,
                    desc,
                    source,
                )

                if nlk in ("ok", "203"):
                    # Preserve firmware compatibility for requested `ok`.
                    # Fresh Android cleanup `ok` has no operation ID and is
                    # still indistinguishable from an acknowledgement.
                    if physical_unlock:
                        self._attr_changed_by = None
                        self._last_unlock_method = "PHYSICAL"
                    self._locked = False
                    self._schedule_relock()
                else:
                    self._attr_changed_by = None
                    if nlk == "206":
                        _LOGGER.warning(
                            "Zemote lock %s: unlock blocked — vacation mode ON",
                            self._serial,
                        )
                    else:
                        _LOGGER.warning(
                            "Zemote lock %s: NLK=%s — %s",
                            self._serial,
                            nlk,
                            desc,
                        )

        if changed:
            self.async_write_ha_state()

    def _schedule_unlock_timeout(self) -> None:
        self._cancel_unlock_timeout()
        self._unlock_pending_cancel = async_call_later(
            self.hass,
            UNLOCK_RESPONSE_TIMEOUT_SECS,
            self._unlock_timed_out,
        )

    @callback
    def _unlock_timed_out(self, _now: Any) -> None:
        self._unlock_pending_cancel = None
        self._unlock_request_started_at = None
        if not self._unlock_pending:
            return
        self._unlock_pending = False
        self._attr_changed_by = None
        _LOGGER.warning(
            "Zemote lock %s: unlock request timed out after %ds",
            self._serial,
            UNLOCK_RESPONSE_TIMEOUT_SECS,
        )
        self.async_write_ha_state()

    def _cancel_unlock_timeout(self) -> None:
        if self._unlock_pending_cancel is not None:
            self._unlock_pending_cancel()
            self._unlock_pending_cancel = None

    def _clear_unlock_pending(self) -> None:
        self._cancel_unlock_timeout()
        self._unlock_pending = False
        self._unlock_request_started_at = None

    @callback
    def _schedule_relock(self) -> None:
        self._cancel_relock()
        self._relock_cancel = async_call_later(
            self.hass, AUTO_RELOCK_SECS, self._do_relock
        )
        _LOGGER.debug("Zemote lock %s: auto-relock in %ds", self._serial, AUTO_RELOCK_SECS)

    @callback
    def _do_relock(self, _now: Any) -> None:
        _LOGGER.info("Zemote lock %s: auto-relocking", self._serial)
        self._attr_changed_by = None
        self._locked = True
        self._relock_cancel = None
        self.async_write_ha_state()

    def _cancel_relock(self) -> None:
        if self._relock_cancel is not None:
            self._relock_cancel()
            self._relock_cancel = None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_STATE_UPDATED}_{self._serial}",
                self._handle_update,
            )
        )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_LOCK_ACCESS, self._handle_access_event)
        )

    async def async_will_remove_from_hass(self) -> None:
        self._clear_unlock_pending()
        self._cancel_relock()
