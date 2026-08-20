#!/usr/bin/env bash
# Install the Zemote custom integration into a Home Assistant config directory.
# Usage: bash install.sh [/path/to/homeassistant/config]

set -euo pipefail

REPO_URL="https://github.com/AryanKedare/home-assistant-zemote"
BRANCH="ha-zemote"
INTEGRATION_NAME="zemote"
CONFIG_DIR="${1:-/config}"
CUSTOM_COMPONENTS_DIR="${CONFIG_DIR}/custom_components"
DEST_DIR="${CUSTOM_COMPONENTS_DIR}/${INTEGRATION_NAME}"
TMP_DIR="$(mktemp -d)"

cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

info() { printf '[INFO] %s\n' "$*"; }
ok() { printf '[ OK ] %s\n' "$*"; }
fail() {
  printf '[ERROR] %s\n' "$*" >&2
  exit 1
}

for cmd in curl unzip; do
  command -v "$cmd" >/dev/null 2>&1 || fail "'$cmd' is required but not installed."
done

[[ -d "$CONFIG_DIR" ]] || fail "Config directory '$CONFIG_DIR' does not exist."
mkdir -p "$CUSTOM_COMPONENTS_DIR"

ZIP_FILE="${TMP_DIR}/zemote.zip"
ZIP_URL="${REPO_URL}/archive/refs/heads/${BRANCH}.zip"

info "Downloading Zemote integration from ${REPO_URL} (${BRANCH})..."
curl -fsSL "$ZIP_URL" -o "$ZIP_FILE" || fail "Download failed."
unzip -q "$ZIP_FILE" -d "$TMP_DIR"

EXTRACTED_ROOT="${TMP_DIR}/home-assistant-zemote-${BRANCH}"
[[ -d "$EXTRACTED_ROOT" ]] || fail "Unexpected GitHub archive layout."

if [[ -d "${EXTRACTED_ROOT}/custom_components/${INTEGRATION_NAME}" ]]; then
  SRC_DIR="${EXTRACTED_ROOT}/custom_components/${INTEGRATION_NAME}"
elif [[ -f "${EXTRACTED_ROOT}/manifest.json" ]]; then
  SRC_DIR="$EXTRACTED_ROOT"
else
  fail "Could not locate the Zemote integration files."
fi

RUNTIME_FILES=(
  "__init__.py"
  "climate.py"
  "config_flow.py"
  "const.py"
  "cover.py"
  "fan.py"
  "ir.py"
  "light.py"
  "lock.py"
  "lock_access.py"
  "manifest.json"
  "protocol.py"
  "remote.py"
  "sensor.py"
  "shadow.py"
  "strings.json"
  "switch.py"
)

for file in "${RUNTIME_FILES[@]}"; do
  [[ -f "${SRC_DIR}/${file}" ]] || fail "Required integration file is missing: ${file}"
done

if [[ -d "$DEST_DIR" ]]; then
  info "Replacing existing installation at ${DEST_DIR}..."
  rm -rf "$DEST_DIR"
fi
mkdir -p "$DEST_DIR"

for file in "${RUNTIME_FILES[@]}"; do
  cp "${SRC_DIR}/${file}" "${DEST_DIR}/${file}"
done

# Brand assets are optional at runtime; copy supported images when present but
# never copy repository metadata such as .DS_Store or docs.
if [[ -d "${SRC_DIR}/brand" ]]; then
  mkdir -p "${DEST_DIR}/brand"
  for asset in icon.png logo.png icon@2x.png logo@2x.png; do
    if [[ -f "${SRC_DIR}/brand/${asset}" ]]; then
      cp "${SRC_DIR}/brand/${asset}" "${DEST_DIR}/brand/${asset}"
    fi
  done
fi

ok "Installed Zemote to ${DEST_DIR}."
printf '\nRestart Home Assistant, then add Zemote from Settings -> Devices & services.\n'
