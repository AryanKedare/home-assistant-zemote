from __future__ import annotations

import json
import logging
import os
import ssl
import tempfile
import time
import uuid
from typing import Any

import boto3
import certifi
import paho.mqtt.client as mqtt

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import (
    DOMAIN,
    AWS_REGION_COGNITO,
    AWS_REGION_DYNAMO,
    AWS_IOT_ENDPOINT,
    IDENTITY_POOL_ID,
    IOT_POLICY_NAME,
    PLATFORMS,
    SIGNAL_STATE_UPDATED,
    IR_REMOTE_TABLES,
    IR_POWER_ON_FUNCTIONS,
    IR_POWER_OFF_FUNCTIONS,
    IR_POWER_TOGGLE_FUNCTIONS,
)

_LOGGER = logging.getLogger(__name__)

CERT_STORAGE_KEY = f"{DOMAIN}_cert"
CERT_STORAGE_VERSION = 1

try:
    from paho.mqtt.client import CallbackAPIVersion
    _PAHO_V2 = True
except ImportError:
    _PAHO_V2 = False


async def _load_or_create_cert(hass: HomeAssistant, creds: dict, region: str) -> dict:
    store = Store(hass, CERT_STORAGE_VERSION, CERT_STORAGE_KEY)
    cert_data = await store.async_load()
    if cert_data:
        _LOGGER.debug("Zemote: loaded existing X.509 cert from storage")
        return cert_data
    _LOGGER.info("Zemote: creating new X.509 certificate via AWS IoT...")
    cert_data = await hass.async_add_executor_job(_create_cert, creds, region)
    await store.async_save(cert_data)
    _LOGGER.info("Zemote: certificate created and stored (id: %s...)", cert_data["certificateId"][:16])
    return cert_data


def _create_cert(creds: dict, region: str) -> dict:
    iot = boto3.client(
        "iot",
        region_name=region,
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretKey"],
        aws_session_token=creds["SessionToken"],
    )
    result = iot.create_keys_and_certificate(setAsActive=True)
    cert_data = {
        "certificateArn": result["certificateArn"],
        "certificateId": result["certificateId"],
        "certificatePem": result["certificatePem"],
        "privateKey": result["keyPair"]["PrivateKey"],
    }
    iot.attach_policy(policyName=IOT_POLICY_NAME, target=cert_data["certificateArn"])
    return cert_data


async def _async_refresh_entry_data(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Refresh cloud device metadata on every integration setup/reload.

    Config entries previously kept the discovery snapshot forever.  Refreshing
    here means renamed/added/removed devices, room changes, lock device IDs and
    IR profile metadata are picked up after a normal integration reload.
    Stored data remains the fallback if AWS is temporarily unavailable.
    """
    email = str(entry.data.get("email") or "").strip()
    if not email:
        return

    try:
        from .config_flow import _fetch_account_data

        refreshed = await hass.async_add_executor_job(_fetch_account_data, email)
    except Exception as err:
        _LOGGER.warning(
            "Zemote: runtime device refresh failed for %s; using stored device data: %s",
            email,
            err,
        )
        return

    if not refreshed.get("devices"):
        _LOGGER.warning(
            "Zemote: runtime refresh returned no devices for %s; keeping stored device data",
            email,
        )
        return

    new_data = {**dict(entry.data), **refreshed}
    if new_data != dict(entry.data):
        hass.config_entries.async_update_entry(entry, data=new_data)
        _LOGGER.info(
            "Zemote: refreshed runtime device metadata (%d devices)",
            len(refreshed.get("devices", [])),
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await _async_refresh_entry_data(hass, entry)

    identity_id = entry.data.get("identity_id", "")
    creds = await hass.async_add_executor_job(
        _fetch_cognito_credentials, identity_id, AWS_REGION_COGNITO
    )
    cert_data = await _load_or_create_cert(hass, creds, AWS_REGION_COGNITO)

    hub = ZemoteHub(hass, entry, cert_data, creds)
    try:
        await hass.async_add_executor_job(hub.setup)
    except Exception as err:
        raise ConfigEntryNotReady(f"Zemote setup failed: {err}") from err

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = hub
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hub: ZemoteHub = hass.data[DOMAIN][entry.entry_id]
    hub.disconnect()
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id)
    return ok


def _fetch_cognito_credentials(identity_id: str, region: str) -> dict:
    cognito = boto3.client("cognito-identity", region_name=region)
    if not identity_id:
        identity_id = cognito.get_id(IdentityPoolId=IDENTITY_POOL_ID)["IdentityId"]
    return cognito.get_credentials_for_identity(IdentityId=identity_id)["Credentials"]


class ZemoteHub:
    """Central hub — one per config entry / Zemote account."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        cert_data: dict,
        creds: dict | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self._cert_data = cert_data
        self._creds: dict = creds or {}
        self._mqtt = None
        self._disconnecting = False
        self.devices: list[dict] = entry.data.get("devices", [])
        self.device_states: dict[str, dict] = {}

    def setup(self) -> None:
        self._connect_mqtt()
        self._ping_all()

    def disconnect(self) -> None:
        self._disconnecting = True
        if self._mqtt:
            try:
                self._mqtt.disconnect()
                self._mqtt.loop_stop()
            except Exception:
                pass
            self._mqtt = None

    def _connect_mqtt(self) -> None:
        cert_pem = self._cert_data["certificatePem"]
        key_pem = self._cert_data["privateKey"]

        cert_file = tempfile.NamedTemporaryFile(suffix=".pem", delete=False, mode="w")
        cert_file.write(cert_pem)
        cert_file.flush()
        cert_file.close()

        key_file = tempfile.NamedTemporaryFile(suffix=".key", delete=False, mode="w")
        key_file.write(key_pem)
        key_file.flush()
        key_file.close()

        try:
            if _PAHO_V2:
                client = mqtt.Client(
                    callback_api_version=CallbackAPIVersion.VERSION2,
                    client_id=str(uuid.uuid4()),
                    protocol=mqtt.MQTTv311,
                )
            else:
                client = mqtt.Client(client_id=str(uuid.uuid4()), protocol=mqtt.MQTTv311)

            client.tls_set(
                ca_certs=certifi.where(),
                certfile=cert_file.name,
                keyfile=key_file.name,
                tls_version=ssl.PROTOCOL_TLS_CLIENT,
            )
            client.reconnect_delay_set(min_delay=1, max_delay=30)

            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_shadow_message

            client.connect(AWS_IOT_ENDPOINT, port=8883, keepalive=300)
            client.loop_start()

            for _ in range(100):
                if client.is_connected():
                    break
                time.sleep(0.1)
            else:
                client.loop_stop()
                raise TimeoutError("Zemote: MQTT TLS connection timed out after 10s")

            self._mqtt = client
            self._disconnecting = False
            _LOGGER.info(
                "Zemote: connected to AWS IoT (%s) via X.509/TLS port 8883",
                AWS_IOT_ENDPOINT,
            )
        finally:
            os.unlink(cert_file.name)
            os.unlink(key_file.name)

    @staticmethod
    def _reason_code_value(reason: Any) -> int:
        value = getattr(reason, "value", reason)
        try:
            return int(value)
        except (TypeError, ValueError):
            return -1

    def _on_connect(self, client, userdata, flags, rc_or_reason, properties=None) -> None:
        rc = self._reason_code_value(rc_or_reason)
        if rc != 0:
            _LOGGER.error("Zemote MQTT connect failed rc=%s", rc_or_reason)
            return

        self._subscribe_all(client)

        if self._mqtt is client:
            self._ping_all(client)
            _LOGGER.info("Zemote: MQTT reconnected; subscriptions restored")

    def _on_disconnect(self, client, userdata, rc_or_flags, rc=None, properties=None) -> None:
        reason = rc if rc is not None else rc_or_flags
        code = self._reason_code_value(reason)
        if self._disconnecting or code == 0:
            return
        _LOGGER.warning(
            "Zemote MQTT unexpectedly disconnected (rc=%s); Paho will reconnect automatically",
            reason,
        )

    def _subscribe_all(self, client=None) -> None:
        mqtt_client = client or self._mqtt
        if mqtt_client is None:
            return
        for serial in {d["serialNumber"] for d in self.devices}:
            for suffix in ("update/accepted", "get/accepted"):
                topic = f"$aws/things/{serial}/shadow/{suffix}"
                mqtt_client.subscribe(topic, qos=0)
                _LOGGER.debug("Zemote: subscribed to %s", topic)

    def _publish_with_client(self, client, serial: str, payload: dict) -> bool:
        topic = f"$aws/things/{serial}/shadow/update"
        msg = json.dumps({"state": {"desired": payload}})
        info = client.publish(topic, msg, qos=0)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            _LOGGER.warning(
                "Zemote: MQTT publish failed rc=%s serial=%s",
                info.rc,
                serial,
            )
            return False
        _LOGGER.debug("Zemote -> %s : %s", topic, msg[:200])
        return True

    def _ping_all(self, client=None) -> None:
        """Send startup/reconnect pings to non-lock devices only."""
        mqtt_client = client or self._mqtt
        if mqtt_client is None or not mqtt_client.is_connected():
            return

        lock_serials = {
            d["serialNumber"] for d in self.devices if d.get("platform") == "lock"
        }
        non_lock_serials = {
            d["serialNumber"]
            for d in self.devices
            if d.get("platform") != "lock"
        }
        for serial in non_lock_serials:
            self._publish_with_client(mqtt_client, serial, {"PING": "ping"})
        if lock_serials:
            _LOGGER.debug(
                "Zemote: skipping startup/reconnect ping for lock(s) %s to prevent stale NLK replay",
                lock_serials,
            )

    def _on_shadow_message(self, client, userdata, message) -> None:
        try:
            parts = message.topic.split("/")
            serial = parts[2] if len(parts) > 2 else "unknown"
            outer = json.loads(message.payload.decode("utf-8"))
            state = outer.get("state", {})
            if isinstance(state, str):
                state = json.loads(state)

            reported = state.get("reported", {})
            if isinstance(reported, str):
                reported = json.loads(reported)

            if not reported:
                _LOGGER.debug("Zemote: skipping no-reported message on %s", serial)
                return

            _LOGGER.debug("Zemote shadow %s -> %s", serial, reported)
            self.device_states[serial] = {
                **self.device_states.get(serial, {}),
                **reported,
            }

            # Keep AWS shadow metadata out of device_states, but forward it to
            # entity listeners. A fresh per-field timestamp lets the lock
            # distinguish a real physical unlock report from an old NLK value
            # replayed inside a later get/update response.
            metadata = outer.get("metadata", {})
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except json.JSONDecodeError:
                    metadata = {}
            reported_metadata = (
                metadata.get("reported", {}) if isinstance(metadata, dict) else {}
            )
            field_timestamps: dict[str, Any] = {}
            if isinstance(reported_metadata, dict):
                for key, value in reported_metadata.items():
                    if isinstance(value, dict) and "timestamp" in value:
                        field_timestamps[key] = value.get("timestamp")

            dispatch_reported = dict(reported)
            dispatch_reported["__zemote_shadow_context__"] = {
                "topic": message.topic,
                "timestamp": outer.get("timestamp"),
                "version": outer.get("version"),
                "field_timestamps": field_timestamps,
            }
            self.hass.loop.call_soon_threadsafe(
                async_dispatcher_send,
                self.hass,
                f"{SIGNAL_STATE_UPDATED}_{serial}",
                dispatch_reported,
            )
        except Exception as err:
            _LOGGER.error("Zemote shadow parse error [%s]: %s", message.topic, err)

    def publish(self, serial: str, payload: dict, _bypass_check: bool = False) -> bool:
        """Publish a desired shadow update and report whether it was queued."""
        if self._mqtt is None or not self._mqtt.is_connected():
            _LOGGER.warning("Zemote: MQTT not connected, dropping publish to %s", serial)
            return False
        return self._publish_with_client(self._mqtt, serial, payload)

    def set_channel(self, serial: str, channel_key: str, value: int | str) -> bool:
        return self.publish(serial, {channel_key: value})

    def get_channel_state(self, serial: str, channel_key: str) -> Any:
        return self.device_states.get(serial, {}).get(channel_key)

    async def async_send_ir_command(
        self,
        serial: str,
        sur_type: str,
        brand: str,
        codeset: str,
        want_on: bool,
    ) -> bool:
        """Fire an IR command for a SUR device via the shadow 'code' key."""
        if want_on:
            code = (
                self._device_ir_code(serial, "surCodeOn")
                or self._device_ir_code(serial, "surCode")
            )
        else:
            code = (
                self._device_ir_code(serial, "surCodeOff")
                or self._device_ir_code(serial, "surCode")
            )

        if not code:
            _LOGGER.error(
                "Zemote IR: no IR code stored for serial=%s sur_type=%s want_on=%s. "
                "Reload the integration to re-sync devices.",
                serial,
                sur_type,
                want_on,
            )
            return False

        if not self.publish(serial, {"code": code}):
            return False
        _LOGGER.info(
            "Zemote IR: sent %s command to serial=%s type=%s code[0:40]=%s",
            "ON" if want_on else "OFF",
            serial,
            sur_type,
            code[:40],
        )
        return True

    def _device_ir_code(self, serial: str, field: str) -> str | None:
        """Return the stored IR code string for a given field from device config."""
        for dev in self.devices:
            if dev.get("serialNumber") == serial:
                val = dev.get(field, "") or ""
                return val if val else None
        return None
