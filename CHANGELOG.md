# Changelog

All notable changes to the Zemote Home Assistant integration are documented here.

## 1.8.0 - 2026-11-05

- Migrated AC temperature unit and target attributes to Home Assistant's native
  temperature API, removing 2026.11 deprecation warnings. Kept property adapters
  for older HA versions and preserved the 16–30°C range and one-degree step.
- Registered lock battery independently of audit-history availability, retried
  failed shadow reads, and added a read-only MQTT GET fallback. Kept valid
  percentages across BAT acknowledgements and shared numeric battery_level with
  the lock for HomeKit battery support.
- Added an AC Power switch with plain On/Off controls that follows the existing
  climate entity and delegates to its power commands.
- Rounded HomeKit half-degree/unit-converted temperature requests to supported
  whole-degree targets before range validation, fixing rejected endpoint writes.
- Limited AC targets to 16–30°C in one-degree steps, independently of incidental
  profile values. Reject invalid targets before loading a profile or sending IR,
  and ignore out-of-range target feedback.
- Fixed AC climate entities failing to register when the initial profile update
  wrote state before Home Assistant assigned an entity ID. Profile loading now
  updates attributes only, with state written after registration.
- Matched Android fan speed values, dimmer levels, curtain direction/duration
  commands, wired IR output prefixes and separate RGB channel groups.
- Corrected the lock vacation-setting flag independently of speaker volume.
- Prevented cached/old lock responses from completing a pending unlock request.
- Retried unavailable AC profiles without requiring an integration reload.
- Hardened MQTT startup, cancellation, reload, shutdown and failed publishes.
- Applied shadow state on Home Assistant's loop with per-field version ordering.
- Paginated account discovery and removed unused legacy IR cache requests and
  host clock mutation during login.

## 1.7.0 - 2026-08-21

### Added

- Smart-lock access history backed by Zemote's lock audit data.
- `Last Unlock` sensor with actor, method, user ID and recent unlock metadata.
- Registered fingerprint-slot summary without exposing biometric templates.
- Physical lock state transitions suitable for HomeKit/Apple Home notifications.
- Runtime device metadata refresh when the integration is loaded.

### Fixed

- Hardened MQTT publish/reconnect handling and restored subscriptions after reconnects.
- Correlated Home Assistant lock commands with live responses so stale Thing Shadow values cannot cause false unlocks.
- Allowed trusted private home VLAN origins while using Home Assistant's resolved request address instead of raw forwarded headers.
- Confirmed vacation-mode changes from actual lock responses instead of optimistic state only.
- Preserved physical fingerprint/PIN/manual unlock state transitions while rejecting stale `NLK` replay.
- Stabilized lock-audit deduplication when Zemote rewrites or prepends its S3 log.
- Refreshed lock audit data promptly after a physical unlock with short retries for delayed actor records.
- Corrected Zemote lock-log timestamp parsing to the mobile app's `MM.HH.DD.MM.YY` wire format.
- Fixed RGB/MOODlight brightness scaling and startup state restoration.
- Synced AC power, temperature, fan and swing state from `ACParams` feedback.
- Treated stopped/unknown curtains as indeterminate instead of falsely open.
- Removed duplicate lock Activity/Logbook paths and deprecated device metadata usage.

### Maintenance

- Removed the unused duplicate MOODlight platform implementation.
- Simplified HACS metadata.
- Cleaned the installer so it copies only Home Assistant runtime files.
- Removed repository junk and unrelated legacy HomeKit helper notes.
