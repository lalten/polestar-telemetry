# Deployment and operation

[`docker-compose.yml`](../docker-compose.yml) runs two services using the pre-built multi-arch image `ghcr.io/lalten/polestar-telemetry:latest` (`linux/amd64` and `linux/arm64`):

- **`collector`** — polls the Polestar API, writes to `/data/telemetry.db`, sends optional freshness heartbeats/alerts, and takes automatic daily gzipped backups into `/data/backups/`.
- **`app`** — serves the Streamlit dashboard on port `8501` (never receives your Polestar API credentials).
- **`webhook`** (optional, `carstatsviewer` profile) — receives [Car Stats Viewer](#car-stats-viewer-webhook-optional) posts on port `8502`.

Both services set `restart: unless-stopped`, include Docker health checks, and share `/data`.

## Quick start (Docker Compose)

```sh
curl -fsSLO https://raw.githubusercontent.com/lalten/polestar-telemetry/main/docker-compose.yml
curl -fsSLO https://raw.githubusercontent.com/lalten/polestar-telemetry/main/.env.example
mv .env.example .env && chmod 600 .env
# edit .env: fill in POLESTAR_APP_ID, POLESTAR_SECRET and POLESTAR_ACCOUNT_ID
docker compose up -d
```

Check status with `docker compose ps`. The dashboard is at <http://127.0.0.1:8501>. The first data appears after the first poll (up to 5 minutes).

`BIND_ADDR` defaults to `127.0.0.1` and `PORT` defaults to `8501`. Set `BIND_ADDR=0.0.0.0` (or a private/Tailscale IP) to reach the dashboard from other devices or a reverse proxy.

## Storage and permissions

By default, `DATA_DIR` is unset and Docker creates a named volume `telemetry` owned by `10001:10001`—this works out of the box with no folder setup or permission tweaks.

If you prefer a host directory on disk (for example for easier host backups or direct editing of `config.toml`), create it first and set:

```text
DATA_DIR=/path/to/polestar-data
PUID=1000
PGID=1000
```

Use the UID/GID of the host user that owns that directory. All stack variables can also be supplied directly through your environment instead of a `.env` file.

## Optional `config.toml`

`config.toml` is optional and lives inside the shared data volume at `/data/config.toml` (defaults apply if missing). If you use a host bind mount (`DATA_DIR=...`), place [`config.example.toml`](../config.example.toml) at `$DATA_DIR/config.toml`. With a named volume, you can copy it in via:

```sh
docker compose cp config.example.toml collector:/data/config.toml
```

Edits apply on the next poll (and on dashboard reload) without restarting the containers. Because it lives inside `/data/` rather than being bind-mounted as a single file, atomic-save editors keep working without inode issues.

## Access and the login page

The dashboard listens on `127.0.0.1:8501` by default. Decide who can see your drives and charging places before changing `BIND_ADDR`.

- **Single sign-on (OIDC, required):** Uses Streamlit's built-in `st.login` / `st.logout` / `st.user` with any OpenID Connect provider. Until all five provider settings below are set, the dashboard refuses access (`/_stcore/health` stays available for Docker healthchecks).
- **Configure the provider:** Add to `.env` (or the same keys under `[auth]` in `config.toml`):
  ```sh
  AUTH_REDIRECT_URI=https://<your-dashboard-host>/oauth2callback
  AUTH_COOKIE_SECRET=<run: openssl rand -base64 32>
  AUTH_CLIENT_ID=<Application / Client ID>
  AUTH_CLIENT_SECRET=<Application / Client secret>
  AUTH_SERVER_METADATA_URL=https://<your-idp>/.well-known/openid-configuration
  ```
  `python -m polestar.serve` (the container's default command) writes these to a temporary `0600` file for Streamlit at startup and deletes it on exit, so there is no `secrets.toml` to manage. Only the `app` container receives them. Most providers require HTTPS on `redirect_uri` (terminate TLS with Caddy, nginx, Tailscale Serve, or Cloudflare Tunnel in front of `127.0.0.1:8501`). OIDC settings are read at startup: restart `app` after changing them.
- **Bootstrap admin:** Set `AUTH_ADMINS=you@example.com` in `.env` (comma-separated for multiple) or `[auth] admins = ["you@example.com"]` in `config.toml`. Bootstrap admins can always sign in and edit, and cannot be removed or demoted from the UI.
- **Invite users:** Signed-in admins get a **Users** tab to add emails to the SQLite allowlist (as viewer or admin), toggle roles, or remove users. Share the dashboard URL with them; no invite emails are sent.
- **Secrets hygiene:** Keep `.env` (and `config.toml` if it holds secrets) at mode `600`; both are excluded from git and Docker builds. `/_stcore/health` and static files answer without a login.
- **Limits:** `st.login` keeps a signed identity cookie for 30 days; removing a user in the **Users** tab revokes access immediately (the `Now` tab re-checks every 60 seconds). Always serve over HTTPS or a private network such as Tailscale.

## Stale-data alert and health checks

History cannot be re-fetched, so a collector that quietly stops is the worst failure. Freshness checking is built directly into the `collector` container—no host timer needed:

- **Docker health check:** runs `python -m polestar.freshness --check` every 5 minutes and marks `collector` unhealthy if no data arrived from the API within `ALERTS_STALE_HOURS` / `[alerts] stale_hours` (default 6). Before the first successful poll it reports healthy.
- **External heartbeat (`ALERTS_HEARTBEAT_URL` / `[alerts] heartbeat_url`):** set to a [Healthchecks.io](https://healthchecks.io) check URL (period 15 min, grace 30 min). The collector pings it while fresh and pings `/fail` when stale. If the whole host or container stops, Healthchecks alerts you from outside.
- **Push notifications (`ALERTS_NOTIFY_URL` / `[alerts] notify_url`):** ntfy-style POST (`Title` header + plain-text body) on stale/recovery transitions and backup failures. Nothing from the database is ever sent.
- Both URLs are secrets; keep them out of git.

## Backups

History cannot be re-fetched (the API only returns the current state), so back the database up.

- **Automatic (built in):** while `BACKUP_DIR` / `[backup] dir` is set (default `/data/backups` in Docker Compose), the `collector` takes a WAL-safe online SQLite backup once every `BACKUP_INTERVAL_HOURS` / `[backup] interval_hours` (default 24), gzips it with mode `0600` (directory `0700`), and keeps the newest `BACKUP_KEEP` / `[backup] keep` copies (default 14; set `0` to disable). Backup failures are logged and sent to `ALERTS_NOTIFY_URL` if configured.
- **Manual inside the container:**
  ```sh
  docker compose exec collector python -m polestar.backup
  ```
- **Copy off-volume to the host:**
  ```sh
  docker compose exec -T collector python -m polestar.backup --stdout > ~/polestar-backups/telemetry-$(date +%Y%m%d-%H%M).db.gz
  ```
  Copies contain the VIN and coordinates—keep them off shared storage with mode `0600` (directory `0700`).

## Update

```sh
docker compose pull && docker compose up -d
```

## Period reports (optional, API-key providers)

Weekly, monthly, quarterly and yearly reports are written by calling an LLM provider API over HTTPS with an API key from `.env` (`REPORT_ANTHROPIC_API_KEY`, `REPORT_OPENAI_API_KEY`, `REPORT_GEMINI_API_KEY`, `REPORT_MISTRAL_API_KEY` or `REPORT_XAI_API_KEY`, plus optional `REPORT_PROVIDER`, `REPORT_MODEL` and `REPORT_BASE_URL` — all also settable under `[report]` in `/data/config.toml`), one per calendar period once it ends.

Scheduling is built directly into the `collector` container—no host cron needed. The schedule is stored in SQLite (`report_schedule`, defaulting to weekly—Mondays at `00:00` in `TIMEZONE` / `timezone`—whenever an LLM API key is configured, and configurable to daily, weekly, monthly, quarterly, or yearly) and generates any due periods. Configure or disable it in **the dashboard's Settings tab** under "Reports" (requires OIDC admin access); changes apply on the next collector poll without restarting containers.

For an immediate manual run inside the container:

```sh
docker compose exec collector python -m polestar.report --generate --period 2026-W47
```

Only aggregated figures are sent, never the VIN or coordinates.

**On a deployed stack, trigger reports from the Report tab (under "Generate report", requires OIDC admin access) or via `docker compose exec collector python -m polestar.report`.** `docker-compose.yml` passes the report API key and `REPORT_*` settings to both `collector` and `app` (`app` still never receives your Polestar API credentials). `uv run python -m polestar.report` is for development and writes into the local file `data/telemetry.db`, not the container volume.

If a run fails (for example, a missing or revoked API key), the Report tab keeps the previous report and shows a warning with the failed step. The same warning goes to stderr and, if `ALERTS_NOTIFY_URL` is set, to your phone—never database data.

## Car Stats Viewer webhook (optional)

[Car Stats Viewer](https://github.com/Ixam97/CarStatsViewer) runs on the car's infotainment and can POST dense telemetry to a webhook: a real-time sample every 5 seconds, a driving point about every 100 m and each finished charging session with its charge curve. The `webhook` service stores these as [snapshots](database.md#snapshot-domains) next to the Polestar API data.

1. Set `CARSTATSVIEWER_USERNAME` and `CARSTATSVIEWER_PASSWORD` in `.env`, or in the dashboard's **Settings** tab (admins only; applies on the next post, no restart). The webhook answers `503` until both are set.
2. Check that the webhook knows your VIN. **The VIN is optional everywhere else, but the webhook needs one**, because Car Stats Viewer doesn't send it. The webhook uses `POLESTAR_VIN` if it's set, otherwise the first VIN the collector has stored. Set `POLESTAR_VIN` if you use Car Stats Viewer without Polestar API access, or if your account has more than one car (otherwise the rows may be filed under the wrong one). Until a VIN is known the webhook answers `503`: the app keeps drive points and charging sessions queued and resends them, but live readings from that time are lost.
3. Start it: `docker compose --profile carstatsviewer up -d`. It listens on `${BIND_ADDR}:${WEBHOOK_PORT}` (default `127.0.0.1:8502`).
4. Publish it over **HTTPS on the public internet**: Android only allows HTTPS, and the car posts over its own mobile data, so a tailnet-only address such as Tailscale Serve is unreachable. Tailscale Funnel, Cloudflare Tunnel or Caddy in front of port `8502` all work. Any path is accepted, so one rule on a hostname you already serve is enough, such as sending `/webhook` to port `8502`. Only the webhook needs to be public: the dashboard can stay private.
5. In Car Stats Viewer, open **API settings → HTTP Webhook**: enter the HTTPS URL, the same username and password, and enable it. The telemetry type picks real-time samples, drive points, or both; drive points and charging sessions are queued in the car while offline and resent until the webhook answers `200`. **Upload Database to API** in the trip history backfills the app's whole database once; resent rows are deduplicated.

Only Basic Auth protects the endpoint, so use a long random password. The webhook gets no Polestar or LLM credentials. With location sharing on in the app, the stored rows contain positions: they are covered by the same [privacy notes](database.md#privacy) as the rest of the database. Successful posts are not logged: turn on **Show status icon on main screen** in the app's webhook settings to see the connection state in the car, and run `docker compose logs -f webhook` to see failed requests.

## Troubleshooting

- **Status and logs:** `docker compose ps`, `docker compose logs -f collector` (one line per poll that stored new rows; a parked car can log nothing for hours, so check liveness with `docker compose exec collector python -m polestar.freshness`, which prints the seconds since the last successful poll), and `docker compose logs -f app`.
- **Collector logs `HTTP 429`:** the Polestar Data Portal enforces 10,000 requests/day (100/min burst), shared across all clients on the same account. Each poll makes 15 requests, so raise `POLL_INTERVAL` / `POLL_INTERVAL_ACTIVE` (e.g. `300` / `120`) and wait for the daily quota window to reset. See [API rate limits and polling](configuration.md#api-rate-limits-and-polling).
- **Permission denied on `/data`:** with a host bind mount (`DATA_DIR`), make sure `PUID:PGID` matches the owner of that folder on the host (or unset `DATA_DIR` to use the named volume).
- **A domain returning 404** (e.g. saved charge locations on some cars) is skipped silently by design.
- **A report was "stored" but the Report tab doesn't show it:** it probably went into a local DB via `uv run python -m polestar.report`. Regenerate it from the Report tab or run `docker compose exec collector python -m polestar.report --generate --force --period <period-id>`.
- **Times one hour off:** set `timezone` in `/data/config.toml` (default `Europe/Paris`).
- **Empty dashboard on a new install:** wait for the first poll (up to 5 minutes).
- **Report tab shows a failure warning:** check `docker compose logs collector` and retry from the Report tab; the usual cause is a missing, revoked or rate-limited API key.
