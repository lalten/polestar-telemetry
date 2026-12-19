# Deployment and operation

[`docker-compose.yml`](../docker-compose.yml) runs two services using the pre-built multi-arch image `ghcr.io/lalten/polestar-telemetry:latest` (`linux/amd64` and `linux/arm64`):

- **`collector`** — polls the Polestar API, writes to `/data/telemetry.db`, sends optional freshness heartbeats/alerts, and takes automatic daily gzipped backups into `/data/backups/`.
- **`app`** — serves the Streamlit dashboard on port `8501` (never receives your Polestar API credentials).

Both services set `restart: unless-stopped`, include Docker health checks, and share `/data`.

## Quick start (Docker Compose)

```sh
curl -fsSLO https://raw.githubusercontent.com/lalten/polestar-telemetry/main/docker-compose.yml
curl -fsSLO https://raw.githubusercontent.com/lalten/polestar-telemetry/main/.env.example
mv .env.example .env && chmod 600 .env
# edit .env: fill in APP_ID, SECRET and ACCOUNT_ID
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

- **Add a login (optional):** `DASHBOARD_PASSWORD` puts one shared password in front of the whole dashboard. Unset means no login page.
  - **Hash the password** (recommended; Argon2 includes a random salt and the prompt does not echo):
    ```sh
    docker compose exec -it app python -m polestar.admin
    ```
  - **Put it in `.env`**, in single quotes because the hash contains `$`:
    ```sh
    DASHBOARD_PASSWORD='$argon2id$v=19$m=65536,t=3,p=4$...'
    ```
  - **Restart and sign in with the original password** (not the hash):
    ```sh
    docker compose restart app
    ```
  - A plain-text value also works: anything not starting with `$argon2` is compared as is. `openssl rand -base64 18` makes a good one.
- **Admin password:** `ADMIN_PASSWORD` guards manual charge costs, place labels on the Path tab, and generating reports from the Report tab. It takes the same plain or Argon2 value.
- **`.env` hygiene:** keep it at mode 600 and keep one line per variable.
- **Behaviour:** nothing is read or drawn before sign-in. A session lasts 12 hours (admin: 15 minutes), and five wrong guesses lock every session for a minute.
- **Limits:** no user accounts or per-IP lockout; the hash protects `.env`, not plain HTTP traffic. Keep it on localhost, a VPN (Tailscale), or behind a TLS reverse proxy (Caddy, nginx). `/_stcore/health` and static files answer without a login.

## Stale-data alert and health checks

History cannot be re-fetched, so a collector that quietly stops is the worst failure. Freshness checking is built directly into the `collector` container—no host timer needed:

- **Docker health check:** runs `python -m polestar.freshness --check` every 5 minutes and marks `collector` unhealthy if no data arrived from the API within `[alerts] stale_hours` (default 6). Before the first successful poll it reports healthy.
- **External heartbeat (`HEARTBEAT_URL`):** set to a [Healthchecks.io](https://healthchecks.io) check URL (period 15 min, grace 30 min). The collector pings it while fresh and pings `/fail` when stale. If the whole host or container stops, Healthchecks alerts you from outside.
- **Push notifications (`NOTIFY_URL`):** ntfy-style POST (`Title` header + plain-text body) on stale/recovery transitions and backup failures. Nothing from the database is ever sent.
- Both URLs are secrets; keep them out of git.

## Backups

History cannot be re-fetched (the API only returns the current state), so back the database up.

- **Automatic (built in):** while `BACKUP_DIR` is set (default `/data/backups`), the `collector` takes a WAL-safe online SQLite backup once every `BACKUP_INTERVAL_HOURS` (default 24), gzips it with mode `0600` (directory `0700`), and keeps the newest `BACKUP_KEEP` copies (default 14; set `BACKUP_KEEP=0` to disable). Backup failures are logged and sent to `NOTIFY_URL` if configured.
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

Weekly, monthly, quarterly and yearly reports are written by calling an LLM provider API over HTTPS with an API key from `.env` (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` / `GOOGLE_API_KEY`, `MISTRAL_API_KEY` or `XAI_API_KEY`, plus optional `REPORT_PROVIDER`, `REPORT_MODEL` and `REPORT_BASE_URL` or `[report]` in `/data/config.toml`), one per calendar period once it ends.

Scheduling is built directly into the `collector` container—no host cron needed. By default it checks once a day at `08:15` in `[report] timezone` whenever an LLM API key is configured, generates any due periods, and grades ungraded reports. Configure or disable the schedule via:

- **`REPORT_SCHEDULE`** in `.env` (e.g. `08:15`, or `off` to disable automatic runs)
- **`[report] schedule`** in `/data/config.toml`
- **The dashboard's Report tab** under "Generate report" (unlocked with `ADMIN_PASSWORD`), which overrides config/env immediately without restarting containers and can be reset with "Use default"

For an immediate manual run inside the container:

```sh
docker compose exec collector python -m polestar.report --generate --period 2026-W47
```

Only aggregated figures are sent, never the VIN or coordinates. Each stored report is graded by a second model call (the dashboard's All view shows the best of each kind); a failed grading is retried on the next run.

**On a deployed stack, trigger reports from the Report tab (under "Generate report", unlocked with `ADMIN_PASSWORD`) or via `docker compose exec collector python -m polestar.report`.** `docker-compose.yml` passes the report API key and `REPORT_*` settings to both `collector` and `app` (`app` still never receives your Polestar API credentials). `mise run report` is for development and writes into the local file `data/telemetry.db`, not the container volume.

If a run fails (for example, a missing or revoked API key), the Report tab keeps the previous report and shows a warning with the failed step. The same warning goes to stderr and, if `NOTIFY_URL` is set, to your phone—never database data.

## Troubleshooting

- **Status and logs:** `docker compose ps`, `docker compose logs -f collector` (one line per poll with new row counts per domain), and `docker compose logs -f app`.
- **Collector logs `HTTP 429`:** the Polestar Data Portal enforces 10,000 requests/day (100/min burst), shared across all clients on the same account. Each poll makes 15 requests, so raise `POLL_INTERVAL` / `POLL_INTERVAL_ACTIVE` (e.g. `300` / `120`) and wait for the daily quota window to reset. See [API rate limits and polling](configuration.md#api-rate-limits-and-polling).
- **Permission denied on `/data`:** with a host bind mount (`DATA_DIR`), make sure `PUID:PGID` matches the owner of that folder on the host (or unset `DATA_DIR` to use the named volume).
- **A domain returning 404** (e.g. saved charge locations on some cars) is skipped silently by design.
- **A report was "stored" but the Report tab doesn't show it:** it probably went into a local DB via `mise run report`. Regenerate it from the Report tab or run `docker compose exec collector python -m polestar.report --generate --force --period <period-id>`.
- **Times one hour off:** set `timezone` in `/data/config.toml` (default `Europe/Paris`).
- **Empty dashboard on a new install:** wait for the first poll (up to 5 minutes).
- **"Too many wrong attempts" on login:** five wrong passwords lock every session for a minute; wait and retry.
- **Report tab shows a failure warning:** check `docker compose logs collector` and retry from the Report tab; the usual cause is a missing, revoked or rate-limited API key.
