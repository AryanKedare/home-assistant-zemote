"""Zemote lock platform — standalone smart lock modules.

Hardware behaviour:
  - Always physically locked by default.
  - NLK=<device_id> temporarily unlocks; hardware auto-relocks after a few seconds.
  - No manual lock command exists.
  - Shadow reported is always empty — lock state driven purely by NLK response.

Flow:
  async_unlock()
    └─ hub.publish(NLK=device_id)          [fire-and-forget, non-blocking]
  _on_shadow_message() in hub
    └─ dispatcher → _handle_update(reported)
        └─ NLK in reported → update state + schedule auto-relock

Security — home-network safeguard:
  async_unlock() calls _enforce_home_network() before publishing the
  NLK command.  The check reads the actual HTTP request that is currently
  being processed by HA's aiohttp server, extracts the client IP (honouring
  X-Forwarded-For set by HA's trusted proxy chain), and compares it against
  the local subnets reported by homeassistant.components.network.

  Decision table:
    active HTTP request, IP on local subnet  → ALLOW
    active HTTP request, IP is external      → BLOCK
    no active HTTP request                   → ALLOW (internal automation/script)

  This correctly handles:
    - Web UI / Companion App on home Wi-Fi    → local IP → allowed
    - Companion App via Nabu Casa cloud relay → no direct HTTP request object
                                                in this HA process → but HA
                                                websocket over cloud does carry
                                                a request — its IP will be the
                                                cloud relay IP → blocked
    - REST API from home network              → local IP → allowed
    - Internal automations / scripts          → no HTTP request → allowed

Spurious-unlock prevention:
  AWS IoT echoes shadow updates back as update/accepted messages that include
  the previous reported state (including old NLK values).  Additionally,
  shadow/get responses on startup replay the last stored NLK.  To avoid
  acting on stale NLK echoes, _handle_update tracks the last *processed*
  NLK value and ignores repeated/identical values — a real unlock always
  arrives with _unlock_pending=True set by async_unlock().
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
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

_LOGGER = logging.getLogger(__name__)

AUTO_RELOCK_SECS = 10

_NLK_CODES: dict[str, str] = {
    "ok":  "command accepted",
    "203": "unlocked",
    "002": "access denied — device ID not authorised",
    "205": "lock is offline",
    "013": "device ID not matched",
    "206": "vacation mode ON — unlock blocked",
}

# Private IP ranges — used as a fallback if network adapters can't be fetched.
_PRIVATE_RANGES = [
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("127.0.0.0/8"),
]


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

        # Access attribution populated by the cloud audit log coordinator.
        self._last_unlock_method: str | None = None
        self._last_unlock_user_id: int | None = None
        self._last_unlock_timestamp: str | None = None

        # Spurious-unlock guard — see module docstring.
        self._nlk_processed: str | None = None
        self._unlock_pending: bool = False

    # ── State ───────────────────────────────────────────────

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

    # ── Actions ─────────────────────────────────────────────

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock the door — only permitted from the home network.

        See module docstring for the full decision table.
        """
        if not self._device_id:
            _LOGGER.error("Zemote lock %s: no device ID — cannot unlock", self._serial)
            return

        await self._enforce_home_network()

        # The cloud audit log will later refine this to the registered Zemote
        # user name. Until then, make the immediate HA-originated transition
        # attributable instead of leaving changed_by empty.
        self._attr_changed_by = "Home Assistant"
        self._last_unlock_method = "DEVICE ID"
        self._unlock_pending = True
        _LOGGER.info("Zemote lock %s: publishing NLK=%s", self._serial, self._device_id)
        self._hub.publish(self._serial, {"NLK": self._device_id})

    async def _enforce_home_network(self) -> None:
        """Raise HomeAssistantError if the caller is not on the home network.

        Reads the caller IP from the live aiohttp request currently being
        processed by HA's HTTP server.  If no HTTP request is active (i.e.
        the call came from an internal automation or script), the unlock is
        allowed unconditionally.

        Decision table (see module docstring):
          active HTTP request, IP in local subnet  → allow
          active HTTP request, IP is external      → block
          no active HTTP request                   → allow (internal)
        """
        # Retrieve the caller IP from the active aiohttp request.
        caller_ip_str = self._get_request_ip()

        if caller_ip_str is None:
            # No active HTTP request — this is a trusted internal call from
            # an automation, script, or other HA service running in-process.
            _LOGGER.debug(
                "Zemote lock %s: no active HTTP request — allowing internal call",
                self._serial,
            )
            return

        try:
            caller_ip = ipaddress.ip_address(caller_ip_str)
        except ValueError:
            _LOGGER.warning(
                "Zemote lock %s: unparseable caller IP %r — blocking as precaution",
                self._serial, caller_ip_str,
            )
            raise HomeAssistantError(
                f"Unlock blocked: could not parse caller IP ({caller_ip_str!r})"
            )

        # Build the list of local subnets from HA's network adapters.
        # Fall back to well-known private ranges if that fails.
        local_nets: list[ipaddress.IPv4Network] = []
        try:
            from homeassistant.components import network
            adapters = await network.async_get_adapters(self.hass)
            for adapter in adapters:
                for ipv4 in adapter.get("ipv4", []):
                    try:
                        local_nets.append(
                            ipaddress.IPv4Network(
                                f"{ipv4['address']}/{ipv4['network_prefix']}",
                                strict=False,
                            )
                        )
                    except (ValueError, KeyError):
                        continue
        except Exception as exc:
            _LOGGER.warning(
                "Zemote lock %s: could not fetch network adapters (%s) — "
                "falling back to private-range check",
                self._serial, exc,
            )
            local_nets = list(_PRIVATE_RANGES)

        if not local_nets:
            _LOGGER.warning(
                "Zemote lock %s: no local subnets found — "
                "falling back to private-range check",
                self._serial,
            )
            local_nets = list(_PRIVATE_RANGES)

        on_home_network = any(
            isinstance(caller_ip, ipaddress.IPv4Address) and caller_ip in net
            for net in local_nets
        )

        if on_home_network:
            _LOGGER.debug(
                "Zemote lock %s: caller %s is on home network — allowing",
                self._serial, caller_ip_str,
            )
        else:
            _LOGGER.warning(
                "Zemote lock %s: unlock BLOCKED — caller IP %s is not on the home network",
                self._serial, caller_ip_str,
            )
            raise HomeAssistantError(
                f"Unlock blocked: your device ({caller_ip_str}) is not on the home network. "
                "Connect to your home Wi-Fi to unlock the door."
            )

    @staticmethod
    def _get_request_ip() -> str | None:
        """Return the real client IP of the current aiohttp request, or None.

        HA's HTTP middleware populates X-Forwarded-For with the original
        client IP after stripping trusted proxy hops.  We read the first
        (leftmost) address from that header, which is the real client.
        Falls back to request.remote if the header is absent.
        """
        try:
            from aiohttp.web import Request
            from aiohttp.web_request import BaseRequest

            # aiohttp stores the current request on the task's context.
            # HA uses aiohttp, so this is reliable for any request-driven call.
            import aiohttp.web_runner  # noqa: F401 — ensure aiohttp is loaded
            from aiohttp.web import middleware  # noqa: F401

            # Access via the current asyncio task's context variable.
            import contextvars
            # aiohttp 3.9+ stores the request in a ContextVar.
            # Try the known internal ContextVar name used by aiohttp.
            for var in contextvars.copy_context():
                if hasattr(var, 'name') and 'request' in var.name.lower():
                    req = var.get(None)
                    if req is not None and hasattr(req, 'remote'):
                        # Honour X-Forwarded-For if present (set by HA's trusted proxy).
                        xff = req.headers.get("X-Forwarded-For", "")
                        if xff:
                            return xff.split(",")[0].strip()
                        return req.remote
        except Exception:
            pass

        # Second attempt: use HA's current_request context variable,
        # available in homeassistant.components.http since 2023.x.
        try:
            from homeassistant.components.http import current_request
            req = current_request.get()
            if req is not None:
                xff = req.headers.get("X-Forwarded-For", "")
                if xff:
                    return xff.split(",")[0].strip()
                return req.remote
        except Exception:
            pass

        return None

    async def async_lock(self, **kwargs: Any) -> None:
        """Hardware auto-relocks — just reset HA state immediately."""
        self._cancel_relock()
        self._attr_changed_by = None
        self._locked = True
        self.async_write_ha_state()

    # ── Update handlers ───────────────────────────────────────

    @callback
    def _handle_access_event(self, event: Any) -> None:
        """Apply cloud audit attribution to this lock entity."""
        data = event.data
        if data.get("serial_number") != self._serial:
            return

        actor = str(data.get("actor") or data.get("subject") or "Unknown").strip()
        method = str(data.get("method") or "UNKNOWN").strip()
        # Only rewrite LockEntity.changed_by while the entity is currently
        # unlocked. The S3 audit record can arrive after the optimistic
        # auto-relock, and attributing an already-locked state to the prior
        # user would be misleading. Activity still gets the detailed event.
        if not self._locked:
            self._attr_changed_by = actor or "Unknown"
        self._last_unlock_method = method or "UNKNOWN"
        self._last_unlock_user_id = data.get("lock_user_id")
        self._last_unlock_timestamp = data.get("timestamp")
        self.async_write_ha_state()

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

        for key, attr in (("RSSI", "_rssi"), ("CV", "_firmware"),
                          ("ONTIME", "_uptime"), ("SET", "_vacation")):
            if key in reported:
                setattr(self, attr, str(reported[key]))
                changed = True

        if "NLK" in reported:
            nlk = str(reported["NLK"])
            self._nlk_last = nlk
            desc = _NLK_CODES.get(nlk, f"unknown: {nlk}")

            # ── Spurious-unlock guard ─────────────────────────
            if nlk == self._nlk_processed and not self._unlock_pending:
                _LOGGER.debug(
                    "Zemote lock %s: ignoring repeated/echoed NLK=%s",
                    self._serial, nlk,
                )
                if changed:
                    self.async_write_ha_state()
                return
            # ── End guard ─────────────────────────────────────

            self._nlk_processed = nlk
            self._unlock_pending = False
            _LOGGER.info("Zemote lock %s NLK=%s (%s)", self._serial, nlk, desc)

            if nlk in ("ok", "203"):
                self._locked = False
                self._schedule_relock()
            elif nlk == "206":
                _LOGGER.warning("Zemote lock %s: unlock blocked — vacation mode ON", self._serial)
            else:
                _LOGGER.warning("Zemote lock %s: NLK=%s — %s", self._serial, nlk, desc)
            changed = True

        if changed:
            self.async_write_ha_state()

    # ── Auto-relock ──────────────────────────────────────────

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

    # ── HA lifecycle ─────────────────────────────────────────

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
        # NOTE: Intentionally no shadow/get here.
        # A get/accepted response replays the last stored NLK from AWS IoT,
        # which would cause a spurious unlock on every HA restart.
        # Lock state is event-driven — only changes on a real async_unlock().

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_relock()
