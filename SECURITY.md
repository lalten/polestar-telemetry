# Security

## What to know before you expose this

- The dashboard shows your trips, charging places and car state. It **requires OIDC sign-in** (no anonymous access): configure the `AUTH_*` OIDC settings in `.env` (or `[auth]` in `config.toml`) and `AUTH_ADMINS` / `[auth] admins`. Until configured, the dashboard blocks all access. Serve it over HTTPS or keep it on localhost or a private network such as Tailscale. See [Access and the login page](docs/deployment.md#access-and-the-login-page).
- `.env` holds your Polestar API credentials. Keep it out of git (it is ignored) and at mode 600. The app only uses read-only API scopes and cannot control the car.
- The optional Car Stats Viewer webhook has to be reachable from the internet, because the car posts over its own mobile data, and only Basic Auth protects it. Serve it over HTTPS with a long random password; it accepts data but never serves any. See [Car Stats Viewer webhook](docs/deployment.md#car-stats-viewer-webhook-optional).
- The database and its backups contain the VIN and positions. Do not share them.
- Weekly-report prompts contain aggregated figures only, never the VIN or coordinates (a test enforces this).

## Reporting a vulnerability

Please report it privately through GitHub's "Report a vulnerability" button on the repository's Security tab, not in a public issue. This is a personal project: expect a reply within a few days, not an SLA.
