"""DynamoDB remote-data loader used by Zemote IR entities."""
from __future__ import annotations

from typing import Any

import boto3

from .const import (
    AWS_REGION_COGNITO,
    AWS_REGION_DYNAMO,
    IDENTITY_POOL_ID,
    IR_REMOTE_CONFIG,
)
from .ir import command_from_entry, normalize_function


def _fresh_dynamo(identity_id: str):
    cognito = boto3.client("cognito-identity", region_name=AWS_REGION_COGNITO)
    if not identity_id:
        identity_id = cognito.get_id(IdentityPoolId=IDENTITY_POOL_ID)["IdentityId"]
    creds = cognito.get_credentials_for_identity(IdentityId=identity_id)["Credentials"]
    session = boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretKey"],
        aws_session_token=creds["SessionToken"],
        region_name=AWS_REGION_DYNAMO,
    )
    return session.resource("dynamodb", region_name=AWS_REGION_DYNAMO)


def fetch_remote_profile(
    identity_id: str,
    sur_type: str,
    brand: str,
    codeset: str,
) -> dict[str, Any]:
    """Return the Android remote record and normalized command list."""
    key = " ".join(str(sur_type).upper().replace("_", " ").split())
    cfg = IR_REMOTE_CONFIG.get(key) or IR_REMOTE_CONFIG.get(str(sur_type).upper())
    if not cfg:
        raise ValueError(f"Unsupported Zemote remote type: {sur_type}")

    dynamo = _fresh_dynamo(identity_id)
    table = dynamo.Table(cfg["table"])
    item = table.get_item(Key={"brand": brand, "codeset": codeset}).get("Item")
    if not item:
        raise ValueError(
            f"No Zemote remote data for type={sur_type} brand={brand} codeset={codeset}"
        )

    raw_entries = item.get(cfg["data_field"]) or []
    if not isinstance(raw_entries, list):
        raw_entries = []

    is_ac = key == "AC"
    commands = [command_from_entry(item, entry, is_ac=is_ac) for entry in raw_entries]
    commands = [cmd for cmd in commands if cmd.get("rawData") and cmd.get("rawDataLength")]
    return {
        "type": key,
        "table": cfg["table"],
        "frequency": str(item.get("frequency") or item.get("frequencyy") or "38"),
        "commands": commands,
    }


def find_power_command(commands: list[dict[str, Any]], turn_on: bool) -> dict[str, Any] | None:
    preferred = (
        ["AC ON", "POWER ON", "ON", "POWER"]
        if turn_on
        else ["AC OFF", "POWER OFF", "OFF", "POWER"]
    )
    for wanted in preferred:
        for command in commands:
            if normalize_function(command.get("function")) == wanted:
                return command
    return None
