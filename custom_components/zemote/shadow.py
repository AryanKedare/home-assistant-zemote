"""Safe direct AWS IoT Thing Shadow reads.

Lock metadata is read outside the MQTT dispatcher so a persisted NLK response
cannot be mistaken for a fresh unlock event when Home Assistant starts.
"""
from __future__ import annotations

import json
from typing import Any

import boto3

from .const import AWS_IOT_ENDPOINT, AWS_REGION_COGNITO, IDENTITY_POOL_ID


def fetch_reported_shadow(identity_id: str, serial: str) -> dict[str, Any]:
    cognito = boto3.client("cognito-identity", region_name=AWS_REGION_COGNITO)
    if not identity_id:
        identity_id = cognito.get_id(IdentityPoolId=IDENTITY_POOL_ID)["IdentityId"]
    creds = cognito.get_credentials_for_identity(IdentityId=identity_id)["Credentials"]

    client = boto3.client(
        "iot-data",
        region_name=AWS_REGION_COGNITO,
        endpoint_url=f"https://{AWS_IOT_ENDPOINT}",
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretKey"],
        aws_session_token=creds["SessionToken"],
    )
    response = client.get_thing_shadow(thingName=serial)
    payload = response["payload"].read()
    outer = json.loads(payload.decode("utf-8"))
    state = outer.get("state", {})
    reported = state.get("reported", {})
    return reported if isinstance(reported, dict) else {}
