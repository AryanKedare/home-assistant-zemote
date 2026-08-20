"""Constants for Zemote integration."""

DOMAIN = "zemote"

# Keep the existing config-entry schema version. Runtime-compatible additions
# do not require rewriting entry.data.
CONFIG_VERSION = 6

# AWS
AWS_REGION_COGNITO = "ap-southeast-1"
AWS_REGION_DYNAMO = "ap-south-1"
AWS_IOT_ENDPOINT = "adw6e1ab8zihe-ats.iot.ap-southeast-1.amazonaws.com"
IDENTITY_POOL_ID = "ap-southeast-1:e1070201-318a-4cbd-a07e-f8c90bf81af5"
IOT_POLICY_NAME = "zemote_policy"

# DynamoDB / S3 names recovered from the Zemote Android app.
TABLE_MASTER = "Master"
TABLE_MODULE_DATA = "Module_Data"
TABLE_ROOM = "Room"
TABLE_LOCK_ACCESS = "Lock_Access_Data"
LOCK_LOG_BUCKET = "zemotesmartlocklogs"

# Android DynamoDBMapper table names and the command-array attribute used by
# the normal remote-control screen.
IR_REMOTE_CONFIG: dict[str, dict[str, str]] = {
    "AC": {"table": "AC_remote_data", "data_field": "acData"},
    "TV": {"table": "TV_remote_data", "data_field": "tvData"},
    "DVD": {"table": "DVD_BD_remote_data", "data_field": "dvdData"},
    "DVD/BD PLAYER": {"table": "DVD_BD_remote_data", "data_field": "dvdData"},
    "HOME_THEATRE": {"table": "HomeTheatre_remote_data", "data_field": "htData"},
    "HOME THEATRE": {"table": "HomeTheatre_remote_data", "data_field": "htData"},
    "PROJECTOR": {"table": "Projector_remote_data", "data_field": "pjData"},
}
IR_REMOTE_TABLES = {key: value["table"] for key, value in IR_REMOTE_CONFIG.items()}

IR_POWER_ON_FUNCTIONS = ["ac on", "power on", "on"]
IR_POWER_OFF_FUNCTIONS = ["ac off", "power off", "off"]
IR_POWER_TOGGLE_FUNCTIONS = ["power", "pwr"]

PLATFORMS = ["light", "switch", "fan", "cover", "lock", "sensor", "climate"]
SIGNAL_STATE_UPDATED = "zemote_state_updated"
EVENT_LOCK_ACCESS = f"{DOMAIN}_lock_access"

DIMMER_NA = "NA"
DIMMER_YES = "1"
FAN_TYPE_PREFIXES = ("F",)
LIGHT_TYPE_PREFIXES = ("L",)

SUR_TYPE_MAP = {
    "TV": "switch",
    "AC": "climate",
    "DTH": "switch",
    "DVD": "switch",
    "DVD/BD PLAYER": "switch",
    "HOME_THEATRE": "switch",
    "HOME THEATRE": "switch",
    "PROJECTOR": "switch",
    "MOODLIGHT": "moodlight",
}

LOCK_TYPE_PREFIXES = ("DL",)
MOODLIGHT_SERIAL_PREFIX = "cesrm"
