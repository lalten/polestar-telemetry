# Configuration

## Credentials (`.env`, never committed)

Register for API access on the [Polestar Data Portal](https://data-portal.polestar.com/) (a developer account under the EU Data Act, tied to a Polestar ID that is linked to your car; [terms](https://www.polestar.com/ie/legal/terms-conditions/data-portal)). Create a credential there. It gives you three values, which go into `.env`:

It gives you three values: Client ID, Client secret and Account ID. They go into `.env` as `APP_ID`, `SECRET` and `ACCOUNT_ID` (table below).

`M2M_ENDPOINT` is the token URL of the API's server (defaults to `https://pc-api.polestar.com/eu-north-1/data-portal/m2m/token`, see [`api.json`](../api.json)). The app asks for the read-only `pdp-telemetry/*` and `pdp-charging/*` scopes on its own, so there is nothing to select. Keep the secret out of git (`.env` is ignored) and treat it like a password. [evcc](https://docs.evcc.io/en/vehicles/polestar) documents the same three values.

| Variable | Portal label | Meaning |
|---|---|---|
| `M2M_ENDPOINT` | | Optional token URL (defaults to EU Data Portal endpoint; may end in `/token`) |
| `APP_ID` | Client ID | API client ID |
| `SECRET` | Client secret | API client secret |
| `ACCOUNT_ID` | Account ID | Sent as the `x-client-id` header (defaults to `APP_ID` when unset or empty) |
| `ANTHROPIC_API_KEY` | | Optional API key for period reports via Anthropic |
| `OPENAI_API_KEY` | | Optional API key for period reports via OpenAI |
| `GEMINI_API_KEY` | | Optional API key for period reports via Google Gemini (`GOOGLE_API_KEY` is also accepted) |
| `MISTRAL_API_KEY` | | Optional API key for period reports via Mistral |
| `XAI_API_KEY` | | Optional API key for period reports via xAI |
| `DASHBOARD_PASSWORD` | | Optional login page for the whole dashboard, see [Access](deployment.md#access-and-the-login-page) |
| `ADMIN_PASSWORD` | | Optional. Unlocks the few things the dashboard can change (manual charge costs, place labels, and generating reports); without it editing and web report triggers are off. Generate one with `openssl rand -base64 18`. Both password variables accept an Argon2 hash, see [Access](deployment.md#access-and-the-login-page) |

Optional environment variables: `DB_PATH` (default `data/telemetry.db`, `/data/telemetry.db` in Docker), `CONFIG_PATH` (default `config.toml`, `/data/config.toml` in Docker), `BATTERY_KWH` (usable capacity used for energy estimates, default 78, unverified), `POLESTAR_VIN` (pick one car when the account has more than one; also skips `/v1/vehicles` calls), `BIND_ADDR` (address the dashboard binds to, default `127.0.0.1`), `PORT` (host port for the dashboard, default `8501`), `DATA_DIR` (Docker volume name or host directory mounted at `/data`, default `telemetry`), `PUID` and `PGID` (container user/group IDs, default `10001`), `REPORT_ENABLED` (`true`/`false`), `REPORT_PROVIDER` (`anthropic`, `openai`, `gemini`, `mistral` or `xai`), `REPORT_MODEL` (optional model override), `REPORT_BASE_URL` (optional custom endpoint), `NOTIFY_URL` (ntfy-style failure/recovery notifications, see [Stale-data alert](deployment.md#stale-data-alert-and-health-checks)), `HEARTBEAT_URL` (Healthchecks.io ping URL for the collector), `BACKUP_DIR` (default `/data/backups` in Docker, `~/polestar-backups` in `deploy/backup.sh`), `BACKUP_KEEP` (number of automatic backups kept, default `14`; `0` disables automatic backups), `BACKUP_INTERVAL_HOURS` (hours between automatic backups, default `24`), `KEEP` (number of copies kept by `deploy/backup.sh`, default `14`), `COMPOSE` (Compose command for `deploy/` scripts, default `docker compose`), `COLLECTOR_SERVICE` (Compose service name for `deploy/` scripts, default `collector`), `POLESTAR_MOCK=1` (show the design mock-up tabs on synthetic data).

## `config.toml`

Personal and gitignored; copy [`config.example.toml`](../config.example.toml). It is re-read on every poll, so edits apply without a restart.

- **Polling:** `[poll] interval` and `interval_active` are the seconds between polls when idle or AC charging and while driving or DC charging (defaults 300 and 60; overridden by `POLL_INTERVAL` / `POLL_INTERVAL_ACTIVE` or the collector flags `--interval` / `--interval-active`). See [API rate limits and polling](#api-rate-limits-and-polling).
- **Locations and prices:** one `[[location]]` per place with `name`, `lat`, `lon`, `radius_m` and `price_per_kwh`. A charge session is priced by the position the car last reported before it started.
  - Optional `[[location.tariff]]` sub-tables give time-of-use pricing: `from`, `to`, `price_per_kwh` and an optional `days` list such as `["sat", "sun"]`. Windows may cross midnight, and `from = to` means the whole day. Each reading interval of a session is priced separately.
  - Optional `session_fee` is a fixed amount added once to each charging session at that place.
  - `[pricing] default_price_per_kwh` covers charges away from any listed place. When unset, the cost there is unknown.
- **Clock:** a top-level `timezone` (default `Europe/Paris`) sets the time shown in the dashboard and the clock for tariffs and weeks. The server containers run in UTC, so this matters.
- **Other tables:** `[report]` has `enabled` (default `true`; `false` hides the Report tab and makes the report script exit without calling any API), `timezone`, `provider` (`anthropic`, `openai`, `gemini`, `mistral` or `xai`; auto-detected when exactly one API key is set in `.env`), `model` (optional; defaults to the provider's default model) and `base_url` (optional custom endpoint, e.g. an OpenAI-compatible proxy). `[service]` has `warn_days` and `warn_km` for the service-due warning. `[alerts]` has `stale_hours` (default 6), the limit for the [stale-data alert](deployment.md#stale-data-alert). `[air]` has `good` and `moderate`, the PM2.5 limits for the Air tab (defaults 5 and 15, after the WHO 2021 guidelines; the unit is assumed to be µg/m³). `[co2]` has `g_per_kwh`, which enables CO2 figures in Insights.

## API rate limits and polling

The [Polestar Data Portal](https://data-portal.polestar.com/) API credentials overview lists the following limits per account:

- **10,000 requests/day**
- **100 requests/minute** burst limit
- No historical data access
- No freshness guarantees

Each poll cycle makes **14 requests** (one per telemetry and charging domain; `GET /v1/vehicles` is cached for 24 hours and skipped entirely when `POLESTAR_VIN` is set), which caps polling at **714 cycles/day** shared across every client using the same account credentials (for example `evcc` or Home Assistant). On HTTP `429`, the collector stops the current cycle immediately and applies exponential backoff across cycles (respecting `Retry-After`).

The daily cap is the binding limit. With the default `300` / `60` intervals, a single client stays under 10,000 requests/day up to just under 9 hours (~8.9 h) of active driving or DC charging per day. AC charging uses `POLL_INTERVAL` (idle), so overnight AC charges do not consume active polling budget; only long road trips (more than ~8.9 h of driving and DC charging in one day) can cross that threshold, where raising `POLL_INTERVAL_ACTIVE` to 90–120 s provides more headroom.

Estimated daily requests for a single client:

| Preset | `POLL_INTERVAL` (idle/AC) | `POLL_INTERVAL_ACTIVE` (driving/DC) | 4 h active + 20 h idle | 12 h active + 12 h idle | Max active / day (< 10k) |
|---|---:|---:|---:|---:|---:|
| Default | `300` | `60` | 6,720 / day | 12,096 / day | ~8.9 h |
| Long-road-trip safe | `300` | `120` | 5,040 / day | 7,056 / day | ~23.7 h |
| Finer active resolution | `600` | `90` | 3,920 / day | 7,728 / day | ~16.8 h |
| Cannot breach 10,000/day | `300` | `150` | 4,704 / day | 6,048 / day | 24 h (8,064 max) |
