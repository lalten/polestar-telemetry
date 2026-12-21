# AGENTS.md

Polestar telemetry is a Python app: the collector stores raw API events in SQLite,
and the Streamlit dashboard and period reports derive summaries on read.
Start with the [README](README.md) or the [code map](docs/development.md#layout).

## Working here

- Never read, print, or commit `.env`, `config.toml`, `secrets.toml`, `.streamlit/secrets.toml`, `data/`, or `export/`.
  Use synthetic data in tests, screenshots, and demos. Show field names or counts,
  not private values. Never include VINs or coordinates in report inputs.
- Commit, push, deploy, contact external services, or install system packages only
  when asked. Check `git diff --cached --name-only` for private paths before staging
  and committing. Use `git commit -s`, verify the `Signed-off-by` trailer, and prefer
  `-S` if a signing key is configured.
- Annotate every function (ruff `ANN`); `uv run ty check` must pass (prek runs it).
- Keep changes small and match existing patterns. After edits to `polestar/` or
  `app.py`, run `uv run pytest -q` (includes a synthetic dashboard run).
  Tests use no network: mock HTTP with `httpx.MockTransport` and point `CONFIG_PATH`
  at a missing file when testing reports. Report test failures verbatim.

## Invariants

- **Dashboard access:** Read data only after the OIDC viewer gate. Check
  `auth.can_edit(DB_PATH)` immediately before every dashboard write; fail closed
  (block both reading and editing) when OIDC `[auth]` is not configured in
  `secrets.toml`. Keep `users` emails out of `stats.py` reports.
- **Telemetry:** Events are sparse and stored in UTC. Align them with `derive._asof`;
  show local times using the configured timezone. One `usageMode` driving window
  is one trip; use odometer gaps only without usage-mode data. Parked positions
  are endpoints, not routes. Energy is estimated; partial charge sessions give
  lower bounds.
- **Pricing:** Pass battery readings and both manual overrides (`manual=`,
  `locations=`) to `derive.price_sessions` so the dashboard and reports agree.
  Keep place labels keyed by `path.seed_key`, not the displayed place number.
- **Storage:** Keep SQLite in WAL mode. Use a guarded migration for new columns.
  Measure liveness with `poll_status.last_ok`, not the newest event.
- **Reports:** Keep the data gate (a period needs trips or charges) and preserve
  the existing report on failure. Scheduled reports run inside `collector` and
  report failures via `freshness.notify` without including data; manual runs use
  the admin-gated Report tab or `python -m polestar.report`.

## Dashboard style

- Use `width="stretch"` for Streamlit. The Now tab stays glanceable: charging notes
  are for exceptions only. Preserve reduced-motion support and Period filtering.
- Keep the design flat: square corners, no boxed cards, regular-weight type.
  Use `polestar/theme.py` for colours: orange primary, gold secondary, grey
  comparison series. Pair status colours with a label and icon.
- Restart Streamlit after changing `polestar/` modules if `watchdog` isn't installed.
  Check visual changes in light, dark, and phone widths using synthetic data
  (`tests/synthetic_db.py`). Keep real data and credentials out of tests and screenshots.

See [configuration](docs/configuration.md), [dashboard behaviour](docs/dashboard.md),
[database details](docs/database.md), and [deployment](docs/deployment.md).
