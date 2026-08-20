"""Zemote smart-lock access users and audit-log helpers."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

from .const import (
    AWS_REGION_COGNITO,
    AWS_REGION_DYNAMO,
    IDENTITY_POOL_ID,
    LOCK_LOG_BUCKET,
    TABLE_LOCK_ACCESS,
)

_ACTIONS = (
    "UNLOCK",
    "ADD USER",
    "DELETE USER",
    "EDIT USER",
    "GET FIELD",
    "ADD ADMIN",
    "EDIT ADMIN",
    "SETTINGS",
)
_USER_FIELDS = (
    "NAME",
    "PIN",
    "Fingerprint ONE",
    "Fingerprint TWO",
    "TIMEBOUND",
    "DEVICE ID",
    "ENABLE",
)
_SETTING_FIELDS = ("PASSAGE", "VACATION", "BEEP VOLUME")


def _credentials(identity_id: str) -> tuple[str, dict[str, Any]]:
    cognito = boto3.client("cognito-identity", region_name=AWS_REGION_COGNITO)
    if not identity_id:
        identity_id = cognito.get_id(IdentityPoolId=IDENTITY_POOL_ID)["IdentityId"]
    creds = cognito.get_credentials_for_identity(IdentityId=identity_id)["Credentials"]
    return identity_id, creds


def _aws_kwargs(creds: dict[str, Any]) -> dict[str, Any]:
    return {
        "aws_access_key_id": creds["AccessKeyId"],
        "aws_secret_access_key": creds["SecretKey"],
        "aws_session_token": creds["SessionToken"],
    }


def _normalise_number(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, Decimal)):
        return int(value)
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def fetch_lock_users(
    identity_id: str,
    serial: str,
    creds: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Fetch the lock's user/fingerprint registry from Lock_Access_Data."""
    if creds is None:
        _, creds = _credentials(identity_id)

    dynamo = boto3.resource(
        "dynamodb",
        region_name=AWS_REGION_DYNAMO,
        **_aws_kwargs(creds),
    )
    table = dynamo.Table(TABLE_LOCK_ACCESS)
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("serialNumber").eq(serial),
    }
    rows: list[dict[str, Any]] = []
    while True:
        response = table.query(**kwargs)
        rows.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key

    users: list[dict[str, Any]] = []
    for row in rows:
        users.append(
            {
                "lock_user_id": _normalise_number(row.get("lock_user_id")),
                "name": str(row.get("name") or "").strip(),
                "fingerprint1": _normalise_number(row.get("fingerprint1")) == 1,
                "fingerprint2": _normalise_number(row.get("fingerprint2")) == 1,
                "enabled": _normalise_number(row.get("enabled")) == 1,
                "temp_access": _normalise_number(row.get("temp_access")) == 1,
                "app_access": _normalise_number(row.get("app")) == 1,
                "time_slot": str(row.get("time_slot") or "").strip() or None,
                "modified_by": str(row.get("modified_by") or "").strip() or None,
                "modified_on": str(row.get("modified_on") or "").strip() or None,
            }
        )

    return sorted(
        users,
        key=lambda item: (
            item["lock_user_id"] is None,
            item["lock_user_id"] if item["lock_user_id"] is not None else 0,
            item["name"].lower(),
        ),
    )


def fetch_lock_log_text(
    identity_id: str,
    serial: str,
    creds: dict[str, Any] | None = None,
) -> str:
    """Download the raw per-lock audit log used by the Zemote Android app."""
    if creds is None:
        _, creds = _credentials(identity_id)

    s3 = boto3.client(
        "s3",
        region_name=AWS_REGION_COGNITO,
        **_aws_kwargs(creds),
    )
    response = s3.get_object(Bucket=LOCK_LOG_BUCKET, Key=f"{serial}.log")
    body = response["Body"].read()
    return body.decode("utf-8", errors="replace")


def decode_lock_action(raw: str) -> str:
    """Decode the compact action/mode field used in Zemote lock log rows."""
    code = str(raw or "").strip()
    if not code.isdigit() or len(code) not in (1, 2):
        return code or "UNKNOWN"

    if len(code) == 1:
        action_type = 0
        action_mode = int(code)
    else:
        action_type = int(code[0])
        action_mode = int(code[1])

    if not 0 <= action_type < len(_ACTIONS):
        return code

    fields = _SETTING_FIELDS if action_type == 7 else _USER_FIELDS
    field_index = action_mode - 1
    if not 0 <= field_index < len(fields):
        return _ACTIONS[action_type]
    return f"{_ACTIONS[action_type]} {fields[field_index]}"


def _parse_log_timestamp(raw: str) -> datetime | None:
    """Parse Zemote's MM.HH.DD.MM.YY lock-log timestamp.

    The Android app splits the dotted timestamp and formats part 1 followed by
    part 0 as ``HHmm``. In other words, the wire format is minute first, then
    hour. Treating it as HH.MM caused every unlock whose minute was >23 to be
    discarded as an invalid hour, which made physical fingerprint/PIN audit
    events appear to stop updating for long stretches.
    """
    parts = str(raw or "").strip().split(".")
    if len(parts) < 5:
        return None
    try:
        minute, hour, day, month, year = (int(part) for part in parts[:5])
        if year < 100:
            year += 2000
        return datetime(year, month, day, hour, minute)
    except (TypeError, ValueError):
        return None


def _source_is_newest_first(records: list[dict[str, Any]]) -> bool:
    """Infer whether the raw S3 file is newest-first or oldest-first.

    Zemote rewrites the whole S3 object, and deployments can contain either
    ordering. Use the first pair with different minute timestamps rather than
    assuming that a larger source line number always means a newer event.
    """
    for left, right in zip(records, records[1:]):
        left_time = left.get("timestamp")
        right_time = right.get("timestamp")
        if left_time == right_time:
            continue
        return bool(left_time and right_time and left_time > right_time)
    # If every row is in the same minute there is no timestamp signal. Keep the
    # raw order, which is safer than inventing a reverse ordering.
    return True


def parse_lock_log(text: str) -> list[dict[str, Any]]:
    """Parse Zemote's `<serial>.log` text into newest-first audit records.

    Zemote timestamps only have minute precision. The raw file order is used as
    the tie-breaker, but its direction is inferred from neighbouring timestamps
    so a newest-first S3 rewrite does not make an older same-minute DEVICE ID
    row outrank a newer fingerprint/PIN row.
    """
    records: list[dict[str, Any]] = []
    for source_index, raw_line in enumerate(str(text or "").splitlines()):
        line = raw_line.strip()
        if not line or any(marker in line for marker in ("undefined", "255", "254")):
            continue

        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4:
            continue

        timestamp = _parse_log_timestamp(parts[1])
        if timestamp is None:
            continue

        subject = "manual" if parts[0] == "0" else parts[0]
        obj = "-" if parts[3] == "0" else parts[3]
        records.append(
            {
                "subject": subject,
                "timestamp": timestamp,
                "action": decode_lock_action(parts[2]),
                "object": obj,
                "raw_action": parts[2],
                "source_index": source_index,
            }
        )

    newest_first_source = _source_is_newest_first(records)
    records.sort(
        key=lambda item: (
            item["timestamp"],
            -item.get("source_index", -1)
            if newest_first_source
            else item.get("source_index", -1),
        ),
        reverse=True,
    )
    return records


def _resolve_actor(
    subject: str,
    users: list[dict[str, Any]],
) -> tuple[str, int | None]:
    if subject.lower() == "manual":
        return "Manual", None

    by_id = {
        str(user["lock_user_id"]): user
        for user in users
        if user.get("lock_user_id") is not None
    }
    if subject in by_id:
        user = by_id[subject]
        return user.get("name") or subject, user.get("lock_user_id")

    subject_lower = subject.lower()
    for user in users:
        name = str(user.get("name") or "").strip()
        if name and name.lower() == subject_lower:
            return name, user.get("lock_user_id")
    return subject, None


def enrich_unlocks(
    records: list[dict[str, Any]],
    users: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return unlock-only records with lock user IDs resolved to names."""
    unlocks: list[dict[str, Any]] = []
    for record in records:
        action = str(record.get("action") or "")
        if not action.startswith("UNLOCK"):
            continue
        actor, user_id = _resolve_actor(str(record.get("subject") or ""), users)
        method = action.removeprefix("UNLOCK").strip() or "UNKNOWN"
        enriched = dict(record)
        enriched.update(
            {
                "actor": actor,
                "lock_user_id": user_id,
                "method": method,
            }
        )
        unlocks.append(enriched)
    return unlocks


def unlock_record_key(event: dict[str, Any]) -> tuple[Any, ...]:
    """Return an event identity that survives S3 line reordering/reindexing.

    `source_index` is deliberately excluded. Zemote rewrites the S3 object, so
    adding a row can move every existing line and would otherwise replay old
    unlocks as if they were new. Multiplicity is tracked by the coordinator,
    allowing two otherwise-identical unlocks in the same minute to remain
    distinct without using an unstable line number.
    """
    return (
        event.get("timestamp"),
        event.get("subject"),
        event.get("raw_action"),
        event.get("object"),
    )


def fetch_lock_access_snapshot(identity_id: str, serial: str) -> dict[str, Any]:
    """Fetch users and audit history without making either source all-or-nothing."""
    _, creds = _credentials(identity_id)

    users: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    users_error: str | None = None
    log_error: str | None = None

    try:
        users = fetch_lock_users(identity_id, serial, creds)
    except Exception as err:  # AWS exceptions differ by service/client version.
        users_error = f"{type(err).__name__}: {err}"

    try:
        records = parse_lock_log(fetch_lock_log_text(identity_id, serial, creds))
    except Exception as err:  # Keep fingerprint data useful if S3 is restricted.
        log_error = f"{type(err).__name__}: {err}"

    unlocks = enrich_unlocks(records, users)
    return {
        "users": users,
        "records": records,
        "unlocks": unlocks,
        "latest_unlock": unlocks[0] if unlocks else None,
        "users_error": users_error,
        "log_error": log_error,
    }
