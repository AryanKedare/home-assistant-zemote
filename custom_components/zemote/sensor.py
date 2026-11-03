"""Zemote sensor platform — lock battery, fingerprint registry and access history."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
import logging
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.components.logbook import async_log_entry
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, EVENT_LOCK_ACCESS, SIGNAL_STATE_UPDATED
from .lock_access import fetch_lock_access_snapshot, unlock_record_key
from .shadow import fetch_reported_shadow
from .protocol import parse_lock_battery as _parse_bat

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=1)
_RECENT_UNLOCK_LIMIT = 10
_FINGERPRINT_USER_LIMIT = 25
# A physical NLK=203 can reach AWS IoT a few seconds before the audit row is
# visible in the S3 lock log. Refresh immediately, then retry a few times while
# keeping the normal one-minute poll as a fallback.
_AUDIT_REFRESH_RETRY_DELAYS = (0, 3, 10, 30)
_BATTERY_REFRESH_SECONDS = 15 * 60
_BATTERY_RETRY_SECONDS = 60


def _event_timestamp(event: dict[str, Any], time_zone: str) -> str | None:
    timestamp = event.get("timestamp")
    if timestamp is None:
        return None
    try:
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=ZoneInfo(time_zone))
        return timestamp.isoformat()
    except (AttributeError, ValueError):
        return str(timestamp)


def _event_attrs(event: dict[str, Any], time_zone: str) -> dict[str, Any]:
    return {
        "actor": event.get("actor"),
        "subject": event.get("subject"),
        "lock_user_id": event.get("lock_user_id"),
        "method": event.get("method"),
        "object": event.get("object"),
        "timestamp": _event_timestamp(event, time_zone),
    }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    access_entities: list[SensorEntity] = []
    locks = [device for device in hub.devices if device.get("platform") == "lock"]
    # Battery discovery must not wait for an unrelated audit/S3 request.
    async_add_entities([ZemoteLockBattery(hub, device) for device in locks], True)

    for device in locks:
        coordinator = ZemoteLockAccessCoordinator(hass, hub, device)
        # Establish the historical baseline before listening for live NLK=203
        # updates. This prevents old S3 rows from being replayed on HA startup.
        # A failed audit fetch leaves these sensors unavailable and polling;
        # it must not abort registration of the independent battery sensor.
        await coordinator.async_refresh()
        coordinator.start_physical_unlock_listener()
        entry.async_on_unload(coordinator.stop_physical_unlock_listener)
        access_entities.extend(
            (
                ZemoteLastUnlockSensor(coordinator, device),
                ZemoteRegisteredFingerprintsSensor(coordinator, device),
            )
        )

    async_add_entities(access_entities, True)


class ZemoteLockAccessCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll Zemote's lock user table and per-lock audit log."""

    def __init__(self, hass: HomeAssistant, hub: Any, device: dict[str, Any]) -> None:
        self._hub = hub
        self._serial = device["serialNumber"]
        self._lock_unique_id = f"zemote_{device['applianceId']}"
        self._lock_name = str(device.get("name") or "Zemote Lock")
        self._identity_id = hub.entry.data.get("identity_id", "")
        self._seen_unlock_counts: Counter[tuple[Any, ...]] | None = None
        self._shadow_unsub = None
        self._audit_retry_cancels: list[Any] = []
        self._last_log_error: str | None = None
        super().__init__(
            hass,
            _LOGGER,
            config_entry=hub.entry,
            name=f"Zemote lock access {self._serial}",
            update_interval=SCAN_INTERVAL,
        )

    def start_physical_unlock_listener(self) -> None:
        """Refresh S3 audit data as soon as the lock reports a physical unlock."""
        if self._shadow_unsub is not None:
            return
        self._shadow_unsub = async_dispatcher_connect(
            self.hass,
            f"{SIGNAL_STATE_UPDATED}_{self._serial}",
            self._handle_lock_shadow_update,
        )

    def stop_physical_unlock_listener(self) -> None:
        """Disconnect the live shadow listener and cancel pending audit retries."""
        if self._shadow_unsub is not None:
            self._shadow_unsub()
            self._shadow_unsub = None
        self._cancel_audit_retries()

    @callback
    def _handle_lock_shadow_update(self, reported: dict[str, Any]) -> None:
        """Schedule prompt audit refreshes after a physical NLK=203 event.

        The live shadow tells us that the door unlocked but not which fingerprint
        or PIN user did it. The real actor still comes only from Zemote's audit
        log, so this merely accelerates fetching the authoritative attribution.
        A stale NLK=203 replay can at worst cause an extra read; the stable audit
        dedupe below prevents any historical Activity rows from being emitted.
        """
        if str(reported.get("NLK") or "").strip() != "203":
            return
        self._schedule_audit_refreshes()

    @callback
    def _schedule_audit_refreshes(self) -> None:
        self._cancel_audit_retries()

        # First request immediately. DataUpdateCoordinator coalesces concurrent
        # refreshes if the regular one-minute poll happens at the same time.
        self.hass.async_create_task(self.async_request_refresh())

        for delay in _AUDIT_REFRESH_RETRY_DELAYS[1:]:
            cancel = async_call_later(
                self.hass,
                delay,
                self._delayed_audit_refresh,
            )
            self._audit_retry_cancels.append(cancel)

    @callback
    def _delayed_audit_refresh(self, _now: Any) -> None:
        self.hass.async_create_task(self.async_request_refresh())

    def _cancel_audit_retries(self) -> None:
        for cancel in self._audit_retry_cancels:
            try:
                cancel()
            except Exception:
                pass
        self._audit_retry_cancels.clear()

    def _event_target(self) -> dict[str, str]:
        """Return entity/device identifiers so Activity can associate the event."""
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            LOCK_DOMAIN,
            DOMAIN,
            self._lock_unique_id,
        )
        if entity_id is None:
            return {}

        target = {"entity_id": entity_id}
        registry_entry = registry.async_get(entity_id)
        if registry_entry is not None and registry_entry.device_id:
            target["device_id"] = registry_entry.device_id
        return target

    def _write_activity_entry(self, event_data: dict[str, Any]) -> None:
        """Emit one HA logbook_entry for notification/Activity compatibility."""
        entity_id = event_data.get("entity_id")
        if not entity_id:
            _LOGGER.debug(
                "Zemote lock %s: no lock entity_id available for Activity entry",
                self._serial,
            )
            return

        actor = str(
            event_data.get("actor") or event_data.get("subject") or "Unknown"
        ).strip() or "Unknown"
        state = self.hass.states.get(entity_id)
        name = state.name if state is not None else self._lock_name
        async_log_entry(
            self.hass,
            name,
            f"unlocked by {actor}",
            DOMAIN,
            entity_id,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            data = await self.hass.async_add_executor_job(
                fetch_lock_access_snapshot,
                self._identity_id,
                self._serial,
            )
        except Exception as err:
            raise UpdateFailed(f"Could not refresh Zemote lock access data: {err}") from err

        unlocks = data.get("unlocks", [])
        current_counts = Counter(unlock_record_key(event) for event in unlocks)

        if self._seen_unlock_counts is None:
            # Seed on first refresh. Historical rows should populate the sensor,
            # not replay into Activity/notifications when Home Assistant starts.
            self._seen_unlock_counts = current_counts
        else:
            # Compare record multiplicity instead of S3 line numbers. Zemote can
            # rewrite/prepend the log object, which shifts every source_index and
            # previously caused old DEVICE ID rows (for example KEDARES F14) to
            # be replayed as if they were new fingerprint unlocks.
            pending_counts = current_counts - self._seen_unlock_counts
            new_unlocks: list[dict[str, Any]] = []
            for event in unlocks:
                key = unlock_record_key(event)
                if pending_counts[key] <= 0:
                    continue
                new_unlocks.append(event)
                pending_counts[key] -= 1

            # `unlocks` is newest-first. Emit oldest-first so multiple genuinely
            # new unlocks arriving between two polls retain their real order.
            for latest in reversed(new_unlocks):
                event_data = {
                    "serial_number": self._serial,
                    **self._event_target(),
                    **_event_attrs(latest, self.hass.config.time_zone),
                }
                self.hass.bus.async_fire(EVENT_LOCK_ACCESS, event_data)
                self._write_activity_entry(event_data)

            if new_unlocks:
                _LOGGER.debug(
                    "Zemote lock %s: emitted %d new audit unlock(s): %s",
                    self._serial,
                    len(new_unlocks),
                    [event.get("actor") for event in new_unlocks],
                )
            self._seen_unlock_counts = current_counts

        if data.get("users_error"):
            _LOGGER.debug(
                "Zemote lock %s: access-user refresh failed: %s",
                self._serial,
                data["users_error"],
            )

        log_error = data.get("log_error")
        if log_error:
            if log_error != self._last_log_error:
                _LOGGER.warning(
                    "Zemote lock %s: audit-log refresh failed: %s",
                    self._serial,
                    log_error,
                )
            self._last_log_error = str(log_error)
        else:
            if self._last_log_error is not None:
                _LOGGER.info("Zemote lock %s: audit-log refresh recovered", self._serial)
            self._last_log_error = None

        return data


class ZemoteLastUnlockSensor(CoordinatorEntity[ZemoteLockAccessCoordinator], SensorEntity):
    """Show who most recently unlocked a Zemote smart lock."""

    _attr_has_entity_name = True
    _attr_name = "Last Unlock"
    _attr_icon = "mdi:account-key"

    def __init__(self, coordinator: ZemoteLockAccessCoordinator, device: dict[str, Any]) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"zemote_{device['applianceId']}_last_unlock"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device["serialNumber"])})

    @property
    def available(self) -> bool:
        return super().available and not (self.coordinator.data or {}).get("log_error")

    @property
    def native_value(self) -> str | None:
        latest = (self.coordinator.data or {}).get("latest_unlock")
        return latest.get("actor") if latest else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        latest = (self.coordinator.data or {}).get("latest_unlock")
        attrs: dict[str, Any] = {}
        if latest:
            attrs.update(_event_attrs(latest, self.hass.config.time_zone))
        attrs["recent_unlocks"] = [
            _event_attrs(event, self.hass.config.time_zone)
            for event in (self.coordinator.data or {}).get("unlocks", [])[:_RECENT_UNLOCK_LIMIT]
        ]
        if (self.coordinator.data or {}).get("log_error"):
            attrs["audit_log_error"] = self.coordinator.data["log_error"]
        return attrs


class ZemoteRegisteredFingerprintsSensor(
    CoordinatorEntity[ZemoteLockAccessCoordinator], SensorEntity
):
    """Expose registered fingerprint slots without exposing biometric data."""

    _attr_has_entity_name = True
    _attr_name = "Registered Fingerprints"
    _attr_icon = "mdi:fingerprint"
    _attr_native_unit_of_measurement = "fingerprints"

    def __init__(self, coordinator: ZemoteLockAccessCoordinator, device: dict[str, Any]) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"zemote_{device['applianceId']}_registered_fingerprints"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device["serialNumber"])})

    @property
    def available(self) -> bool:
        return super().available and not (self.coordinator.data or {}).get("users_error")

    @property
    def native_value(self) -> int:
        return sum(
            int(bool(user.get("fingerprint1"))) + int(bool(user.get("fingerprint2")))
            for user in (self.coordinator.data or {}).get("users", [])
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        users = []
        for user in (self.coordinator.data or {}).get("users", []):
            if not (user.get("fingerprint1") or user.get("fingerprint2")):
                continue
            users.append(
                {
                    "lock_user_id": user.get("lock_user_id"),
                    "name": user.get("name"),
                    "fingerprint_1": bool(user.get("fingerprint1")),
                    "fingerprint_2": bool(user.get("fingerprint2")),
                    "enabled": bool(user.get("enabled")),
                    "temporary_access": bool(user.get("temp_access")),
                }
            )
            if len(users) >= _FINGERPRINT_USER_LIMIT:
                break
        return {"users": users}


class ZemoteLockBattery(SensorEntity):
    """Battery percentage sensor for a Zemote smart lock."""

    _attr_has_entity_name = True
    _attr_name = "Battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_should_poll = True

    def __init__(self, hub: Any, device: dict) -> None:
        self._hub = hub
        self._serial = device["serialNumber"]
        self._identity_id = hub.entry.data.get("identity_id", "")
        self._attr_unique_id = f"zemote_{device['applianceId']}_battery"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._serial)})
        self._pct: int | None = None
        self._display: str | None = None
        self._next_refresh = 0.0
        self._live_updates = 0

        existing = hub.device_states.get(self._serial, {})
        if "BAT" in existing:
            self._apply_battery(existing["BAT"])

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
        # A GET response can arrive during update-before-add, before this
        # listener is attached. Seed again from the hub to close that race.
        existing = self._hub.device_states.get(self._serial, {})
        if "BAT" in existing:
            self._apply_battery(existing["BAT"])

    async def async_update(self) -> None:
        """Refresh cached battery data; HA writes state after this returns."""
        now = monotonic()
        if now < self._next_refresh:
            return
        self._next_refresh = now + _BATTERY_RETRY_SECONDS
        live_updates = self._live_updates
        try:
            reported = await self.hass.async_add_executor_job(
                fetch_reported_shadow, self._identity_id, self._serial
            )
            if live_updates != self._live_updates:
                return  # A newer MQTT measurement arrived during the read.
            if "BAT" in reported and self._apply_battery(reported["BAT"]):
                self._next_refresh = now + _BATTERY_REFRESH_SECONDS
                self._hub.device_states.setdefault(self._serial, {})["BAT"] = reported["BAT"]
                # Share only battery telemetry with the lock entity. In
                # particular, never dispatch persisted NLK from this snapshot.
                async_dispatcher_send(
                    self.hass, f"{SIGNAL_STATE_UPDATED}_{self._serial}",
                    {"BAT": reported["BAT"]},
                )
                return
        except Exception as err:
            _LOGGER.debug("Zemote lock %s: battery shadow read failed: %s", self._serial, err)
        # The certificate may allow MQTT GET even if the Cognito role cannot
        # read via HTTPS. This only reads shadow/get; never publish BAT/PING,
        # UAT or NLK desired values to a lock while refreshing telemetry.
        self._hub.request_shadow(self._serial)

    def _apply_battery(self, raw: Any) -> bool:
        pct, display = _parse_bat(raw)
        if pct is None and display != "offline":
            # The app ignores BAT=ok and U-prefixed registration responses.
            # They must not erase a previously known battery percentage.
            return False
        self._pct, self._display = pct, display
        return True

    @callback
    def _handle_update(self, reported: dict) -> None:
        if "BAT" not in reported:
            return
        if self._apply_battery(reported["BAT"]):
            self._live_updates += 1
            self._next_refresh = monotonic() + _BATTERY_REFRESH_SECONDS
            self.async_write_ha_state()
