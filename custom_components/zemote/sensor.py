"""Zemote sensor platform — lock battery, fingerprint registry and access history."""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.components.logbook import async_log_entry
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, EVENT_LOCK_ACCESS, SIGNAL_STATE_UPDATED
from .lock_access import fetch_lock_access_snapshot
from .shadow import fetch_reported_shadow

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=1)
_RECENT_UNLOCK_LIMIT = 10
_FINGERPRINT_USER_LIMIT = 25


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
    batteries: list[SensorEntity] = []
    access_entities: list[SensorEntity] = []

    for device in hub.devices:
        if device.get("platform") != "lock":
            continue
        batteries.append(ZemoteLockBattery(hub, device))

        coordinator = ZemoteLockAccessCoordinator(hass, hub, device)
        await coordinator.async_config_entry_first_refresh()
        access_entities.extend(
            (
                ZemoteLastUnlockSensor(coordinator, device),
                ZemoteRegisteredFingerprintsSensor(coordinator, device),
            )
        )

    async_add_entities([*batteries, *access_entities], True)


class ZemoteLockAccessCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll Zemote's lock user table and per-lock audit log."""

    def __init__(self, hass: HomeAssistant, hub: Any, device: dict[str, Any]) -> None:
        self._hub = hub
        self._serial = device["serialNumber"]
        self._lock_unique_id = f"zemote_{device['applianceId']}"
        self._lock_name = str(device.get("name") or "Zemote Lock")
        self._identity_id = hub.entry.data.get("identity_id", "")
        self._last_unlock_time = None
        super().__init__(
            hass,
            _LOGGER,
            config_entry=hub.entry,
            name=f"Zemote lock access {self._serial}",
            update_interval=SCAN_INTERVAL,
        )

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
        """Write a standard HA Logbook entry tied to the lock entity."""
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

        latest = data.get("latest_unlock")
        if latest is not None:
            latest_time = latest.get("timestamp")
            if self._last_unlock_time is None:
                self._last_unlock_time = latest_time
            elif latest_time is not None and latest_time > self._last_unlock_time:
                self._last_unlock_time = latest_time
                event_data = {
                    "serial_number": self._serial,
                    **self._event_target(),
                    **_event_attrs(latest, self.hass.config.time_zone),
                }
                self.hass.bus.async_fire(EVENT_LOCK_ACCESS, event_data)
                self._write_activity_entry(event_data)

        if data.get("users_error"):
            _LOGGER.debug(
                "Zemote lock %s: access-user refresh failed: %s",
                self._serial,
                data["users_error"],
            )
        if data.get("log_error"):
            _LOGGER.debug(
                "Zemote lock %s: access-log refresh failed: %s",
                self._serial,
                data["log_error"],
            )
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
        return super().available and not self.coordinator.data.get("log_error")

    @property
    def native_value(self) -> str | None:
        latest = self.coordinator.data.get("latest_unlock")
        return latest.get("actor") if latest else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        latest = self.coordinator.data.get("latest_unlock")
        attrs: dict[str, Any] = {}
        if latest:
            attrs.update(_event_attrs(latest, self.hass.config.time_zone))
        attrs["recent_unlocks"] = [
            _event_attrs(event, self.hass.config.time_zone)
            for event in self.coordinator.data.get("unlocks", [])[:_RECENT_UNLOCK_LIMIT]
        ]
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
        return super().available and not self.coordinator.data.get("users_error")

    @property
    def native_value(self) -> int:
        return sum(
            int(bool(user.get("fingerprint1"))) + int(bool(user.get("fingerprint2")))
            for user in self.coordinator.data.get("users", [])
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        users = []
        for user in self.coordinator.data.get("users", []):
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
