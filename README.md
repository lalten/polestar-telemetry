# Polestar telemetry

Collect, store and understand your Polestar 2 usage: trips, charging, battery, cabin air and weekly, monthly, quarterly and yearly written summaries, in a small self-hosted dashboard.

**[Live demo](https://polestar.lafabrique.ai/)**: the real dashboard on a synthetic car and made-up places, with the clock frozen.

The [Polestar Data Portal API](api.json) only returns the **current state** of the car. It has no history and no trips. This app polls it, keeps every snapshot in SQLite, derives trips and charge sessions from those snapshots, and shows them in a Streamlit dashboard.

<p align="center"><img src="docs/img/tour.gif" alt="Tour of the dashboard: Now, Report, Trips, Charging, Battery, Insights, Path" width="720"></p>

<p align="center">
  <img src="docs/img/now-light.png" alt="Now tab, light theme" width="49%">
  <img src="docs/img/now-dark.png" alt="Now tab, dark theme" width="49%">
</p>
<p align="center">
  <img src="docs/img/charging.png" alt="Charging tab: cost, peak power and savings per session" width="32%">
  <img src="docs/img/report.png" alt="AI-generated period report" width="32%">
  <img src="docs/img/now-phone.png" alt="Now tab on a phone" width="16%">
</p>

<sub>Screenshots use a synthetic car and made-up places (see [`demo/`](demo/)); the sample report was generated from those synthetic figures.</sub>

How it fits together. Both containers pull the pre-built multi-arch image (`ghcr.io/lalten/polestar-telemetry:latest`) and share one `/data` volume. Freshness alerts and daily gzipped backups run inside the collector; optional period reports run inside the collector via an HTTPS LLM provider API key and can be triggered from the host with `deploy/report.sh` (e.g. cron).

```mermaid
flowchart LR
    api["Polestar Data Portal API<br/>read-only GETs"]
    llm["LLM provider API<br/>Anthropic, OpenAI, Gemini,<br/>Mistral or xAI"]
    subgraph host["One machine: Docker Compose"]
        direction LR
        collector["collector<br/>polestar/collect.py<br/>+ heartbeat & daily backup"]
        db[("SQLite (WAL)<br/>/data/telemetry.db<br/>optional config.toml")]
        derive["derive / insights /<br/>charging / stats<br/>(computed on read)"]
        app["Streamlit dashboard<br/>app.py, port 8501"]
        backups[("/data/backups<br/>gzip, keep 14")]
        report["optional host cron<br/>deploy/report.sh"]
    end
    you(["You<br/>browser or phone"])

    api --> collector --> db --> derive --> app --> you
    collector -. "online backup" .-> backups
    report -- "docker compose exec" --> collector
    derive -- "aggregates only,<br/>no VIN or position" --> report
    report -- "HTTPS API key" --> llm
    report -- "Report tab" --> db

    classDef accent fill:#ED760E,stroke:#ED760E,color:#000
    classDef gold fill:#F6BE00,stroke:#F6BE00,color:#000
    classDef grey fill:#ECECE7,stroke:#75787B,color:#000
    classDef dark fill:#53565A,stroke:#53565A,color:#fff
    class collector,app accent
    class report gold
    class derive grey
    class db,backups dark
    class api,llm,you grey
    style host fill:#FFFFFF,stroke:#B1B3B3,stroke-dasharray:4 4,color:#53565A
    linkStyle default stroke:#75787B,stroke-width:1.5px
```

Python 3.11 or newer (developed on 3.15), SQLite, Streamlit, Plotly. Runs on a laptop for development and in two containers (collector and dashboard) via Docker Compose.

## Quick start

Needs Docker with Compose. Register for API access on the [Polestar Data Portal](https://data-portal.polestar.com/) first and note the Client ID, Client secret and Account ID ([how](docs/configuration.md#credentials-env-never-committed)).

### Deploy with Docker Compose

Download `docker-compose.yml` and `.env.example` (or clone the repo), fill in `.env`, and start the stack:

```sh
curl -fsSLO https://raw.githubusercontent.com/lalten/polestar-telemetry/main/docker-compose.yml
curl -fsSLO https://raw.githubusercontent.com/lalten/polestar-telemetry/main/.env.example
mv .env.example .env && chmod 600 .env
# edit .env and set APP_ID, SECRET and ACCOUNT_ID
docker compose up -d
```

Open <http://127.0.0.1:8501>. The first data appears after the first poll (up to 5 minutes).

- **Storage and permissions:** defaults to the named volume `telemetry`; set `DATA_DIR`, `PUID` and `PGID` for a host directory—see [Deployment](docs/deployment.md#storage-and-permissions).
- **No LLM API key?** Set `REPORT_ENABLED=false` (or `[report] enabled = false` in `/data/config.toml`) to hide the Report tab. To enable reports, set one of `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `MISTRAL_API_KEY` or `XAI_API_KEY` in `.env`.
- **Prices, locations, time zone:** optionally place [`config.example.toml`](config.example.toml) at `/data/config.toml` inside the volume (or host folder); changes apply without a restart.
- **Reach it from your phone or add a login:** see [Deployment](docs/deployment.md#access-and-the-login-page).
- **Update:** `docker compose pull && docker compose up -d`.

### Run from source (development)

```sh
mise run setup && mise run smoke    # install, then check credentials (prints field names only)
mise run watch                      # collect in a loop
mise run app                        # dashboard on http://localhost:8501
```

## Documentation

| Page | Covers |
|---|---|
| [Configuration](docs/configuration.md) | Credentials, environment variables, `config.toml` (prices, tariffs, timezone) |
| [The dashboard](docs/dashboard.md) | What each tab shows and how the data behaves |
| [Database](docs/database.md) | The SQLite schema as a diagram, who writes each table, and the keys that outlive the data |
| [Data exports](docs/data-export.md) | Polestar Data Portal exports (`vts.json`, `chronos.json`, `request_rvdc`), Journey Log exports, and route-tracking alternatives |
| [Deployment](docs/deployment.md) | Containers, boot persistence, login page, backups, updates, period reports, troubleshooting |
| [Development](docs/development.md) | Tests, README images, code layout |
| [`SECURITY.md`](SECURITY.md) | What to know before exposing the dashboard, and how to report a vulnerability |
| [`AGENTS.md`](AGENTS.md) | Working rules and invariants for coding agents |

## Roadmap

1. Build the real month-to-month **Compare** view. A mock-up exists (`POLESTAR_MOCK=1`); it needs a few weeks of real history.
2. Import local history into the server database.
3. Optional import of HV battery SoH and cell data from `request_rvdc` exports (the export files and UDS format are documented in [Data exports](docs/data-export.md)).
4. Saved charge locations: the API endpoint exists but returns 404 for this car, so there is nothing to import yet.
5. A step-by-step guide to getting API access, with portal screenshots: the links and values are documented under Credentials, but the portal's own screens (registering, creating the credential, where each value is shown) are not described yet.
6. Full multi-VIN support: vehicle selector in the dashboard and per-VIN reports and manual costs (today `vin` / `POLESTAR_VIN` isolates one car).

## License

[MIT](LICENSE). The bundled Inter font in `static/` is under the SIL Open Font License ([`static/OFL.txt`](static/OFL.txt)). Not affiliated with Polestar; the API terms of the Polestar Data Portal apply to your use of the API.
