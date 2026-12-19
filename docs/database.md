# Database

One SQLite file (`data/telemetry.db`, `/data/telemetry.db` in the containers), in WAL mode so the collector can write while the dashboard reads. The schema is the `SCHEMA` string in `polestar/collect.py`; `collect.connect()` creates anything missing with `CREATE ... IF NOT EXISTS`, so an existing database picks up a new table the next time it is opened.

Raw snapshots are the only record of the car. Trips, charge sessions, places, prices and the Path are **derived on read** and never stored.

```mermaid
erDiagram
    snapshots {
        TEXT vin PK "one car per VIN"
        TEXT domain PK "battery, odometer, location, ..."
        TEXT event_id PK "metaEventId, or a hash of the payload"
        REAL ts "vehicle event time, epoch seconds UTC"
        TEXT received_at
        TEXT payload "the raw JSON event"
    }
    poll_status {
        INTEGER id PK "always 1"
        REAL last_ok "epoch seconds of the last successful poll"
    }
    reports {
        TEXT week PK "ISO week, 2026-W46"
        TEXT created_at
        TEXT model
        TEXT markdown "the summary for a week, month, quarter or year"
        TEXT stats "aggregated JSON it was written from"
    }
    report_failures {
        TEXT week PK "ISO week without a report"
        TEXT failed_at
        TEXT error "the failed step, never data"
    }
    report_schedule {
        INTEGER id PK "always 1"
        INTEGER enabled "NULL or 1 = on, 0 = off"
        TEXT cadence "daily/weekly/monthly/quarterly/yearly, or NULL for weekly"
        TEXT last_run_date "local YYYY-MM-DD of last scheduled check"
        TEXT updated_at
    }
    session_costs {
        INTEGER start_ts PK "charge session start, epoch seconds UTC"
        REAL cost "EUR paid, replaces the estimate"
        TEXT updated_at
    }
    session_locations {
        INTEGER start_ts PK "charge session start, epoch seconds UTC"
        TEXT location "config.toml location name or any label"
        TEXT updated_at
    }
    place_labels {
        TEXT seed PK "first parked position, lat,lon to 4 decimals"
        TEXT label "name shown on the Path tab"
        TEXT updated_at
    }
    users {
        TEXT email PK "lowercased email allowed to sign in via OIDC"
        INTEGER is_admin "1 = admin, 0 = viewer"
        TEXT added_at
    }

    reports |o..o| report_failures : "same week; a stored report clears the failure"
    snapshots }o..o| session_costs : "derived charge session starts at start_ts"
    snapshots }o..o| session_locations : "derived charge session starts at start_ts"
    snapshots }o..o| place_labels : "derived place starts at seed"
```

Dotted lines are conventions kept by the code, not foreign keys: SQLite is not asked to enforce them.

## Tables

| Table | Written by | Holds |
|---|---|---|
| `snapshots` | collector (`collect.store`), Car Stats Viewer webhook (`webhook.ingest`) | One row per telemetry event, the payload untouched. Deduplicated on `(vin, domain, event_id)`, so a poll that sees nothing new inserts nothing. Indexed on `(vin, domain, ts)`. |
| `poll_status` | collector (`collect_once`) | A single row: the time of the last poll that fetched data. Liveness comes from this, not from the newest event, because a parked car sends nothing for hours. |
| `reports` | collector scheduler or dashboard, behind OIDC admin access (`report.store`) | The period summaries, one per period id (`week` column: `2026-W47`, `2026-11`, `2026-Q4` or `2026`), and the aggregates each was written from. No VIN or coordinates. |
| `report_failures` | collector scheduler or dashboard (`report.record_failure`) | A period whose report could not be written; shown as a warning on the Report tab until that period has a report. |
| `report_schedule` | collector scheduler and dashboard, behind OIDC admin access (`report.py`) | Automatic report schedule (`enabled`, `cadence`; defaults to enabled `weekly`, Mondays at `00:00`) and the local `last_run_date`. |
| `session_costs` | dashboard, behind OIDC admin access (`costs.py`) | What you actually paid for a charge session, which replaces the tariff estimate. |
| `session_locations` | dashboard, behind OIDC admin access (`costs.py`) | Where a charge session really was, which replaces the detected place: a `config.toml` location name (priced with its tariff and fee) or any other label (priced at the default price). |
| `place_labels` | dashboard, behind OIDC admin access (`path.py`) | A name for a place the Path tab grouped automatically. |
| `users` | dashboard Users tab, behind OIDC admin access (`auth.py`) | Emails allowed to sign in via OIDC, with `is_admin` role. Bootstrap admins come from `AUTH_ADMINS` / `[auth] admins`. Never read in report stats. |

## Snapshot domains

`snapshots.domain` is one of the API domains in `polestar/client.py`:

- **Telemetry:** `battery`, `odometer`, `location`, `availability` (usage mode), `exterior`, `health`, `parkingClimatization`, `preCleaning` (cabin air).
- **Charging:** `targetSoc`, `ampLimit`, `globalChargeTimer`, `parkingClimateTimer`, plus `chargeLocations` and `isAtChargeLocation`, which return 404 for this car and so store nothing.

The optional [Car Stats Viewer webhook](deployment.md#car-stats-viewer-webhook-optional) adds three more, stored under `POLESTAR_VIN`, or else the first stored VIN, because the app sends none. Times are epoch milliseconds in UTC; nothing on the dashboard reads them yet.

| Domain | One row per | `event_id` | Units |
|---|---|---|---|
| `carStatsViewer` | real-time sample (every 5 s by default, while the infotainment is on) | `timestamp` | `speed` m/s, `power` mW (negative = charging), `batteryLevel` Wh, `stateOfCharge` 0–1, `ambientTemperature` °C |
| `carStatsViewerPoint` | driving point, about every 100 m (`point_marker_type` 1 = drive start, 2 = drive end) | `driving_point_epoch_time` | `energy_delta` Wh, `distance_delta` m, `alt` m |
| `carStatsViewerCharge` | charging session with all its `chargingPoints` | `start_epoch_time-end_epoch_time` | `charged_energy` Wh, `chargeTime` ms, `power` mW |

A charging session that Car Stats Viewer merges with one less than 5 minutes later is resent with the same `start_epoch_time` and a later end, so read the row with the latest `end_epoch_time` per start. Car Stats Viewer only records while the infotainment is on, so its charging sums are lower bounds. `lat`/`lon`/`alt` are missing when location sharing is off in the app. The `abrpPackage` debug field is dropped before storing because it holds the ABRP token and API key.

`derive.load(db, domain)` turns one domain's payloads into a DataFrame (nested keys flattened, `time` in UTC), which every derived view starts from.

## Keys that outlive the data

- **`session_costs.start_ts`** and **`session_locations.start_ts`** are the charge session's start as whole epoch seconds. Sessions are rebuilt from snapshots each time, so the start is the only stable identity they have. If a late event moved a session's start, its corrections would no longer match.
- **`place_labels.seed`** is the rounded position of a place's first reading. The automatic "Place 1", "Place 2" numbers move as history grows, but the first reading of a place never changes.

## Privacy

`snapshots` holds the VIN and real positions: parked positions in `location` payloads and, with location sharing on in Car Stats Viewer, a full route (a position every 5 s and at every driving point) in the `carStatsViewer*` rows. `place_labels.seed` holds rounded coordinates. Treat the file and its backups (`~/polestar-backups`) as personal data: never commit them, and see [Deployment](deployment.md#backups) for the nightly copies.
