from __future__ import annotations

import asyncio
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
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import (
    DOMAIN,
    AWS_REGION_COGNITO,
    AWS_IOT_ENDPOINT,
    IDENTITY_POOL_ID,
    IOT_POLICY_NAME,
    PLATFORMS,
    SIGNAL_STATE_UPDATED,
)

_LOGGER = logging.getLogger(__name__)

CERT_STORAGE_KEY = f"{DOMAIN}_cert"
CERT_STORAGE_VERSION = 1

try:
    from paho.mqtt.client import CallbackAPIVersion
    _PAHO_V2 = True
except ImportError:
    _PAHO_V2 = False


async def _load_or_create_cert(hass: HomeAssistant, identity_id: str, region: str) -> dict:
    store = Store(hass, CERT_STORAGE_VERSION, CERT_STORAGE_KEY)
    cert_data = await store.async_load()
    if cert_data:
        _LOGGER.debug("Zemote: loaded existing X.509 cert from storage")
        return cert_data
    _LOGGER.info("Zemote: creating new X.509 certificate via AWS IoT...")
    creds = await hass.async_add_executor_job(_fetch_cognito_credentials, identity_id, region)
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

    hub = None
    setup_future = None
    try:
        cert_data = await _load_or_create_cert(
            hass, entry.data.get("identity_id", ""), AWS_REGION_COGNITO
        )
        hub = ZemoteHub(hass, entry, cert_data)
        setup_future = asyncio.ensure_future(hass.async_add_executor_job(hub.setup))
        await asyncio.shield(setup_future)
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = hub
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except (Exception, asyncio.CancelledError) as err:
        # Executor work continues after task cancellation. Wait for it before
        # disconnecting, otherwise it could create a new client after cleanup.
        if setup_future is not None:
            try:
                await asyncio.shield(setup_future)
            except Exception:
                pass
        if hub is not None:
            await hass.async_add_executor_job(hub.disconnect)
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if isinstance(err, asyncio.CancelledError):
            raise
        raise ConfigEntryNotReady(f"Zemote setup failed: {err}") from err

    async def _async_stop(_event) -> None:
        await hass.async_add_executor_job(hub.disconnect)

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # A failed platform unload must leave the existing connection operational.
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hub = hass.data[DOMAIN].pop(entry.entry_id)
        await hass.async_add_executor_job(hub.disconnect)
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
    ) -> None:
        self.hass = hass
        self.entry = entry
        self._cert_data = cert_data
        self._mqtt = None
        self._disconnecting = False
        self.devices: list[dict] = entry.data.get("devices", [])
        self.device_states: dict[str, dict] = {}
        self._shadow_versions: dict[str, dict[str, int]] = {}

    def setup(self) -> None:
        self._connect_mqtt()

    def disconnect(self) -> None:
        self._disconnecting = True
        client, self._mqtt = self._mqtt, None
        if client is not None:
            try:
                client.disconnect()
            except Exception as err:
                _LOGGER.debug("Zemote MQTT disconnect error: %s", err)
            finally:
                client.loop_stop()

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

            self._mqtt = client
            self._disconnecting = False
            client.connect(AWS_IOT_ENDPOINT, port=8883, keepalive=300)
            client.loop_start()

            for _ in range(100):
                if client.is_connected():
                    break
                time.sleep(0.1)
            else:
                raise TimeoutError("Zemote: MQTT TLS connection timed out after 10s")

            _LOGGER.info(
                "Zemote: connected to AWS IoT (%s) via X.509/TLS port 8883",
                AWS_IOT_ENDPOINT,
            )
        except Exception:
            self.disconnect()
            raise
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
        if self._disconnecting or self._mqtt is not client:
            return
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
        try:
            info = client.publish(topic, msg, qos=0)
        except (OSError, RuntimeError, ValueError) as err:
            _LOGGER.warning("Zemote: MQTT publish failed serial=%s: %s", serial, err)
            return False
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
        """Decode on Paho's thread; mutate shared state only on HA's loop."""
        if self._disconnecting or self._mqtt is not client:
            return
        try:
            parts = message.topic.split("/")
            if (
                len(parts) != 6
                or parts[:2] != ["$aws", "things"]
                or parts[3] != "shadow"
                or parts[4] not in ("update", "get")
                or parts[5] != "accepted"
                or parts[2] not in {d["serialNumber"] for d in self.devices}
            ):
                return
            outer = json.loads(message.payload.decode("utf-8"))
            if not isinstance(outer, dict):
                return
            state = outer.get("state", {})
            if isinstance(state, str):
                state = json.loads(state)
            if not isinstance(state, dict):
                return
            reported = state.get("reported", {})
            if isinstance(reported, str):
                reported = json.loads(reported)
            if not isinstance(reported, dict) or not reported:
                return
            self.hass.loop.call_soon_threadsafe(
                self._async_process_shadow, client, parts[2], message.topic, outer, reported
            )
        except (ValueError, UnicodeError, TypeError) as err:
            _LOGGER.warning("Zemote shadow parse error [%s]: %s", message.topic, err)

    @callback
    def _async_process_shadow(self, client, serial, topic, outer, reported) -> None:
        if self._disconnecting or self._mqtt is not client:
            return
        version = outer.get("version")
        if isinstance(version, int) and not isinstance(version, bool):
            # Update/accepted may contain only the fields in that update.
            # A later F1 report must not discard an earlier L1 report, nor
            # prevent a same-version full GET from filling unknown fields.
            versions = self._shadow_versions.setdefault(serial, {})
            reported = {
                key: value for key, value in reported.items()
                if version > versions.get(key, -1)
            }
            if not reported:
                return
            versions.update({key: version for key in reported})

        current = self.device_states.setdefault(serial, {})
        for key, value in reported.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value

        metadata = outer.get("metadata", {})
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                metadata = {}
        reported_metadata = metadata.get("reported", {}) if isinstance(metadata, dict) else {}
        field_timestamps = {
            key: value["timestamp"]
            for key, value in reported_metadata.items()
            if isinstance(value, dict) and "timestamp" in value
        } if isinstance(reported_metadata, dict) else {}
        dispatch_reported = dict(reported)
        dispatch_reported["__zemote_shadow_context__"] = {
            "topic": topic,
            "timestamp": outer.get("timestamp"),
            "version": version,
            "field_timestamps": field_timestamps,
        }
        async_dispatcher_send(
            self.hass, f"{SIGNAL_STATE_UPDATED}_{serial}", dispatch_reported
        )

    def publish(self, serial: str, payload: dict, _bypass_check: bool = False) -> bool:
        """Publish a desired shadow update and report whether it was queued."""
        if self._mqtt is None or not self._mqtt.is_connected():
            _LOGGER.warning("Zemote: MQTT not connected, dropping publish to %s", serial)
            return False
        return self._publish_with_client(self._mqtt, serial, payload)

    def set_channel(self, serial: str, channel_key: str, value: int | str) -> bool:
        return self.publish(serial, {"PING": "ping", channel_key: value})

    def request_shadow(self, serial: str) -> bool:
        """Read a stored shadow through MQTT without writing desired commands."""
        client = self._mqtt
        if client is None or not client.is_connected():
            return False
        try:
            info = client.publish(f"$aws/things/{serial}/shadow/get", "{}", qos=0)
        except (OSError, RuntimeError, ValueError) as err:
            _LOGGER.debug("Zemote: shadow GET failed for %s: %s", serial, err)
            return False
        return info.rc == mqtt.MQTT_ERR_SUCCESS

    def get_channel_state(self, serial: str, channel_key: str) -> Any:
        return self.device_states.get(serial, {}).get(channel_key)
