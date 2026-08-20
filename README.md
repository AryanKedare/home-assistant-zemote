# Zemote for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz/)
[![GitHub issues](https://img.shields.io/github/issues/AryanKedare/home-assistant-zemote.svg)](https://github.com/AryanKedare/home-assistant-zemote/issues)

<p align="center">
  <img src="zemote.png" width="280" alt="Zemote">
</p>

An unofficial, community-maintained Home Assistant integration for Zemote smart-home devices. It connects to the same Zemote cloud services used by the mobile app and exposes supported devices as native Home Assistant entities.

> [!IMPORTANT]
> This project is not affiliated with or endorsed by Zemote. Cloud APIs, device firmware, or account behavior can change without notice and may require updates to this integration.

## Supported entities

| Home Assistant entity | Zemote support |
| --- | --- |
| `light` | On/off lights, dimming, RGB and MOODlight control |
| `fan` | On/off and speed control |
| `switch` | Relay modules and supported IR appliances such as TV, DTH, DVD/Blu-ray, Home Theatre and Projector |
| `cover` | Curtains/blinds with open, close and stop |
| `climate` | AC power, target temperature, fan and swing control with `ACParams` feedback |
| `lock` | Smart-lock unlock, live physical-unlock state, automatic relock state and vacation mode |
| `sensor` | Lock battery, Last Unlock and registered fingerprint-slot summary |

## Installation

### HACS custom repository (recommended)

1. Open **HACS** in Home Assistant.
2. Go to **Integrations** and open **Custom repositories**.
3. Add `https://github.com/AryanKedare/home-assistant-zemote` as an **Integration** repository.
4. Search for **Zemote** and install it.
5. Restart Home Assistant.

### Optional installer

The repository also contains `install.sh` for Home Assistant installations with shell access. Review the script before running it, then use:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/AryanKedare/home-assistant-zemote/ha-zemote/install.sh)
```

If your Home Assistant configuration directory is not `/config`, pass it as the first argument:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/AryanKedare/home-assistant-zemote/ha-zemote/install.sh) /path/to/homeassistant/config
```

### Manual installation

Copy the contents of `custom_components/zemote` into:

```text
<home-assistant-config>/custom_components/zemote/
```

Restart Home Assistant after installing or updating the integration.

## Configuration

1. Open **Settings -> Devices & services**.
2. Select **Add Integration**.
3. Search for **Zemote**.
4. Enter your Zemote account credentials and complete setup.

## Troubleshooting

Start by reloading the Zemote integration from **Settings -> Devices & services**. For lock attribution issues, compare the **Last Unlock** sensor and its `recent_unlocks` attributes with the Zemote app's lock history.

When reporting a bug, include:

- Home Assistant version
- Zemote integration version
- affected entity type and device model/serial prefix
- relevant Home Assistant log lines with credentials or personal data removed
- exact steps to reproduce the problem

Report issues at: https://github.com/AryanKedare/home-assistant-zemote/issues

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for release notes.

## License

Released under the [MIT License](LICENSE).
