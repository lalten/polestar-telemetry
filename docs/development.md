# Development

```sh
uv run pytest          # the whole suite; no network calls
uv run ty check        # type check (also a prek hook)
prek install           # install git hooks
prek run --all-files   # run all hooks manually
```

See [`AGENTS.md`](../AGENTS.md) for coding rules and [Deployment](deployment.md) for the server workflow.

## Layout

| Path | Purpose |
|---|---|
| `app.py` | Streamlit dashboard: sidebar, data loading and the tabs |
| `polestar/views.py` | Plotly figures, status badges and charging notes used by the tabs |
| `polestar/client.py` | OAuth token cache and telemetry GETs |
| `polestar/collect.py` | Poll loop, SQLite storage deduped on `metaEventId` |
| `polestar/webhook.py` | Car Stats Viewer webhook receiver (Starlette on uvicorn): Basic Auth, splits each POST into keyed snapshots |
| `polestar/config.py` | `config.toml` loading, location matching, tariffs |
| `polestar/derive.py` | Trips, charge sessions, parked drain, pricing, air quality |
| `polestar/insights.py` | Real-world range, capacity trend, monthly costs, activity grid |
| `polestar/charging.py` | The car's charging settings, plug-state and amp-limit checks |
| `polestar/stats.py` | Period ids and aggregates (week, month, quarter, year) without VIN or coordinates |
| `polestar/report.py` | Period reports: prompt, storage, due periods, API-key provider calls (Anthropic, OpenAI, Gemini, Mistral, xAI) |
| `polestar/auth.py` | OIDC auth helpers, bootstrap admins, SQLite `users` allowlist, temporary Streamlit secrets file |
| `polestar/serve.py` | Dashboard launcher: writes the OIDC settings to a temporary Streamlit secrets file and runs `streamlit run app.py` |
| `polestar/freshness.py` | Poll freshness check (`--check`), Healthchecks.io heartbeat and ntfy notifications |
| `polestar/backup.py` | WAL-safe gzipped online SQLite backups with retention pruning and `--stdout` streaming |
| `polestar/costs.py` | Manual charge costs stored per session |
| `polestar/theme.py` | Chart styling, CSS and the status chip |
| `polestar/path.py` | Path tab: parked places, trip stops, trail map, stays timeline |
| `static/` | Self-hosted Inter font and its licence (`OFL.txt`, must stay next to the font) |
| `docs/img/` | README screenshots and tour |
| `.github/workflows/ci.yml`, `.github/dependabot.yml` | Lint, tests and a Docker image build with a health check on every push; dependency update PRs |
| `LICENSE` | MIT |
| `smoke.py` | Credential and endpoint check |
| `tests/` | pytest suite (no network), including a headless dashboard run and the synthetic DB fixture (`synthetic_db.py`, `synthetic_config.toml`) |
