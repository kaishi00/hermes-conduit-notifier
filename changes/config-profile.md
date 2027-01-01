### New and improved

- **Provider Configuration Profile (`GET /config-profile`, `POST /config-profile/report`, `GET /config-profile/status`)**: Managed Hermes hosts can now ship a Configuration Profile (via `CONDUIT_PUSH_CONFIG_PROFILE`, `conduit-config-profile.json`/`.yaml`, or `plugins.entries.conduit_push.settings.config_profile`) with opinionated `defaults` and `enforced` settings for Conduit clients, and track each connected client's applied profile version and discrepancies for server-side observability.
