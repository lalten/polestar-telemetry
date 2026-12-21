# Configuration

Every application setting can be configured in **both** environment variables (or `.env`) and `config.toml`. Most operational, threshold, pricing, and integration settings can also be edited at runtime from the admin-only **Settings** tab in the dashboard (stored in the SQLite `settings` table).

**Precedence:** explicit CLI/function argument > UI (**Settings** tab / SQLite) > environment variable > `config.toml` > built-in default.

- Empty or whitespace-only environment variables fall back to `config.toml`, then the default.
- For `timezone`, ambient OS `TZ` is checked between `config.toml` and the built-in default (`Europe/Paris`).
- `config.toml` and the SQLite `settings` table are re-read on every poll (and on dashboard reload), so edits apply without a restart. The collector also reloads Polestar credentials and waits cleanly in `--loop` mode until they are configured.
- **Bootstrap-only settings** (`db_path`, `CONFIG_PATH`, `BIND_ADDR`, `PORT`, `DATA_DIR`, `PUID`/`PGID`, `[backup] dir`, and all `[auth]` / `AUTH_*` keys) cannot be changed from the UI and remain env/`config.toml` only.
- Secrets (Polestar credentials, alert URLs, LLM API keys, Car Stats Viewer webhook login) are accepted in `.env`, `config.toml`, and the **Settings** tab (write-only inputs). **`.env` is recommended** when you want to keep credentials out of the database — secrets entered in the UI are stored in `telemetry.db` and included in automatic SQLite backups.

## Complete reference (`config.toml` ↔ environment variable)

| `config.toml` | Environment variable | Type | Default | Notes |
|---|---|---|---|---|
| `db_path` | `DB_PATH` | `str` | `"data/telemetry.db"` | Docker image sets `/data/telemetry.db` |
| `timezone` | `TIMEZONE` | `str` | `"Europe/Paris"` | Ambient OS `TZ` sits below `config.toml` |
| `battery_kwh` | `BATTERY_KWH` | `float` | `78.0` | Usable battery capacity for energy estimates (unverified) |
| `[[location]]` | `LOCATIONS` | JSON array | `[]` | Array of location objects (`name`, `lat`, `lon`, `radius_m`, `price_per_kwh`, optional `session_fee`, `tariff`) |
| `[polestar] app_id` | `POLESTAR_APP_ID` | `str` | unset | Portal **Client ID** (recommended in `.env`) |
| `[polestar] secret` | `POLESTAR_SECRET` | `str` | unset | Portal **Client secret** (recommended in `.env`) |
| `[polestar] account_id` | `POLESTAR_ACCOUNT_ID` | `str` | `app_id` | Portal **Account ID**, sent as `x-client-id` |
| `[polestar] m2m_endpoint` | `POLESTAR_M2M_ENDPOINT` | `str` | EU Data Portal token URL | May end in `/token` |
| `[polestar] vin` | `POLESTAR_VIN` | `str` | unset | Pick one car when the account has more than one; skips `/v1/vehicles`. Needed by the Car Stats Viewer webhook until the collector has stored a car |
| `[poll] interval` | `POLL_INTERVAL` | `int` | `300` | Seconds when idle or AC charging (`--interval` wins) |
| `[poll] interval_active` | `POLL_INTERVAL_ACTIVE` | `int` | `60` | Seconds while driving or DC charging (`--interval-active` wins) |
| `[service] warn_days` | `SERVICE_WARN_DAYS` | `int` | `30` | Service-due warning threshold (days) |
| `[service] warn_km` | `SERVICE_WARN_KM` | `int` | `1500` | Service-due warning threshold (km) |
| `[alerts] stale_hours` | `ALERTS_STALE_HOURS` | `int \| float` | `6` | Stale-data health check and alert threshold |
| `[alerts] heartbeat_url` | `ALERTS_HEARTBEAT_URL` | `str` | unset | Healthchecks.io ping URL (recommended in `.env`) |
| `[alerts] notify_url` | `ALERTS_NOTIFY_URL` | `str` | unset | ntfy-style notification URL (recommended in `.env`) |
| `[backup] dir` | `BACKUP_DIR` | `str` | unset | Docker Compose defaults to `/data/backups` |
| `[backup] keep` | `BACKUP_KEEP` | `int` | `14` | Backups kept (`0` disables automatic backups) |
| `[backup] interval_hours` | `BACKUP_INTERVAL_HOURS` | `int \| float` | `24` | Hours between automatic backups |
| `[auth] admins` | `AUTH_ADMINS` | `list[str]` / CSV | `[]` | Bootstrap OIDC admin email(s); cannot be removed in the UI |
| `[auth] redirect_uri` | `AUTH_REDIRECT_URI` | `str` | unset | OIDC callback, `https://<host>/oauth2callback` |
| `[auth] cookie_secret` | `AUTH_COOKIE_SECRET` | `str` | unset | Signs the login cookie (`openssl rand -base64 32`; recommended in `.env`) |
| `[auth] client_id` | `AUTH_CLIENT_ID` | `str` | unset | OIDC client ID |
| `[auth] client_secret` | `AUTH_CLIENT_SECRET` | `str` | unset | OIDC client secret (recommended in `.env`) |
| `[auth] server_metadata_url` | `AUTH_SERVER_METADATA_URL` | `str` | unset | `https://<idp>/.well-known/openid-configuration` |
| `[carstatsviewer] username` | `CARSTATSVIEWER_USERNAME` | `str` | unset | Car Stats Viewer webhook Basic Auth user; the webhook answers 503 until both are set |
| `[carstatsviewer] password` | `CARSTATSVIEWER_PASSWORD` | `str` | unset | Car Stats Viewer webhook Basic Auth password (recommended in `.env`) |
| `[co2] g_per_kwh` | `CO2_G_PER_KWH` | `float` | unset | Grid carbon intensity; enables CO2 figures in Insights |
| `[air] good` | `AIR_GOOD` | `int \| float` | `5` | PM2.5 "Good" upper limit (assumed µg/m³, WHO 2021) |
| `[air] moderate` | `AIR_MODERATE` | `int \| float` | `15` | PM2.5 "Moderate" upper limit (assumed µg/m³, WHO 2021) |
| `[report] enabled` | `REPORT_ENABLED` | `bool` | `true` | `false` hides the Report tab and skips scheduled reports |
| `[report] provider` | `REPORT_PROVIDER` | `str` | auto | `anthropic`, `openai`, `gemini`, `mistral`, or `xai` |
| `[report] model` | `REPORT_MODEL` | `str` | provider default | Optional model override |
| `[report] base_url` | `REPORT_BASE_URL` | `str` | unset | Optional custom endpoint (e.g. OpenAI-compatible proxy) |
| `[report] anthropic_api_key` | `REPORT_ANTHROPIC_API_KEY` | `str` | unset | Anthropic API key (recommended in `.env`) |
| `[report] openai_api_key` | `REPORT_OPENAI_API_KEY` | `str` | unset | OpenAI API key (recommended in `.env`) |
| `[report] gemini_api_key` | `REPORT_GEMINI_API_KEY` | `str` | unset | Google Gemini API key (recommended in `.env`) |
| `[report] mistral_api_key` | `REPORT_MISTRAL_API_KEY` | `str` | unset | Mistral API key (recommended in `.env`) |
| `[report] xai_api_key` | `REPORT_XAI_API_KEY` | `str` | unset | xAI API key (recommended in `.env`) |
| `[pricing] default_price_per_kwh` | `PRICING_DEFAULT_PRICE_PER_KWH` | `float` | unset | Price for charges away from any listed location |

**Env-only bootstrap / Docker Compose variables:**

- `CONFIG_PATH` — path to `config.toml` (default `config.toml`; `/data/config.toml` in Docker).
- `BIND_ADDR` — dashboard bind address (default `127.0.0.1`).
- `PORT` — host port for the dashboard (default `8501`).
- `WEBHOOK_PORT` — host port for the Car Stats Viewer webhook (default `8502`).
- `DATA_DIR` — Docker volume name or host directory mounted at `/data` (default `telemetry`).
- `PUID`, `PGID` — container user/group IDs (default `10001`).

## Credentials (`.env`, never committed)

Register for API access on the [Polestar Data Portal](https://data-portal.polestar.com/) (a developer account under the EU Data Act, tied to a Polestar ID that is linked to your car; [terms](https://www.polestar.com/ie/legal/terms-conditions/data-portal)). Create a credential there. It gives you three values: Client ID, Client secret and Account ID. They go into `.env` as `POLESTAR_APP_ID`, `POLESTAR_SECRET` and `POLESTAR_ACCOUNT_ID` (or under `[polestar]` in `config.toml`).

`POLESTAR_M2M_ENDPOINT` is the token URL of the API's server (defaults to `https://pc-api.polestar.com/eu-north-1/data-portal/m2m/token`, see [`api.json`](../api.json)). The app asks for the read-only `pdp-telemetry/*` and `pdp-charging/*` scopes on its own, so there is nothing to select. Keep `.env` out of git (it is ignored) and treat the secret like a password. [evcc](https://docs.evcc.io/en/vehicles/polestar) documents the same three values.

For dashboard OIDC sign-in, set the five `AUTH_*` provider keys (or `[auth]` in `config.toml`) and bootstrap admins via `AUTH_ADMINS` or `[auth] admins`; see [Access](deployment.md#access-and-the-login-page). There is no separate `secrets.toml` to manage.

## `config.toml`

Personal and gitignored; copy [`config.example.toml`](../config.example.toml). It is re-read on every poll, so edits apply without a restart.

- **Locations and prices:** one `[[location]]` per place with `name`, `lat`, `lon`, `radius_m` and `price_per_kwh` (or set `LOCATIONS` as a JSON array of objects, or manage them in the admin **Settings** tab). A charge session is priced by the position the car last reported before it started.
  - Optional `[[location.tariff]]` sub-tables give time-of-use pricing: `from`, `to`, `price_per_kwh` and an optional `days` list such as `["sat", "sun"]`. Windows may cross midnight, and `from = to` means the whole day. Each reading interval of a session is priced separately.
  - Optional `session_fee` is a fixed amount added once to each charging session at that place.
  - `[pricing] default_price_per_kwh` (env: `PRICING_DEFAULT_PRICE_PER_KWH`) covers charges away from any listed place. When unset, the cost there is unknown.
- **Clock:** a top-level `timezone` (env: `TIMEZONE`, default `Europe/Paris`) sets the time shown in the dashboard and the clock for tariffs and period reports. The server containers run in UTC, so this matters.

## API rate limits and polling

The [Polestar Data Portal](https://data-portal.polestar.com/) API credentials overview lists the following limits per account:

- **10,000 requests/day**
- **100 requests/minute** burst limit
- No historical data access
- No freshness guarantees

Each poll cycle makes **14 requests** (one per telemetry and charging domain; `GET /v1/vehicles` is cached for 24 hours and skipped entirely when `POLESTAR_VIN` / `[polestar] vin` is set), which caps polling at **714 cycles/day** shared across every client using the same account credentials (for example `evcc` or Home Assistant). On HTTP `429`, the collector stops the current cycle immediately and applies exponential backoff across cycles (respecting `Retry-After`).

The daily cap is the binding limit. With the default `300` / `60` intervals, a single client stays under 10,000 requests/day up to just under 9 hours (~8.9 h) of active driving or DC charging per day. AC charging uses `POLL_INTERVAL` (idle), so overnight AC charges do not consume active polling budget; only long road trips (more than ~8.9 h of driving and DC charging in one day) can cross that threshold, where raising `POLL_INTERVAL_ACTIVE` to 90–120 s provides more headroom.

Estimated daily requests for a single client:

| Preset | `POLL_INTERVAL` (idle/AC) | `POLL_INTERVAL_ACTIVE` (driving/DC) | 4 h active + 20 h idle | 12 h active + 12 h idle | Max active / day (< 10k) |
|---|---:|---:|---:|---:|---:|
| Default | `300` | `60` | 6,720 / day | 12,096 / day | ~8.9 h |
| Long-road-trip safe | `300` | `120` | 5,040 / day | 7,056 / day | ~23.7 h |
| Finer active resolution | `600` | `90` | 3,920 / day | 7,728 / day | ~16.8 h |
| Cannot breach 10,000/day | `300` | `150` | 4,704 / day | 6,048 / day | 24 h (8,064 max) |
