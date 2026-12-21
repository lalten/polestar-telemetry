# Polestar data exports

Polestar exposes two separate export paths: the [Polestar Data Portal](https://data-portal.polestar.com/) export (GDPR / EU Data Act), and the email export from the in-car **Journey Log** app. Neither contains GPS route polylines or replaces live polling.

## Polestar Data Portal exports

An export requested from the [Polestar Data Portal](https://data-portal.polestar.com/) (GDPR / EU Data Act export) produces four data files for a vehicle: `vts.json`, `chronos.json`, `request_rvdc_<uuid>.xml`, and `request_dro_<uuid>.xml`.

### Export contents

| File | Service | Contents | History? |
|---|---|---|---|
| `vts.json` | Vehicle Telemetry Service | Top-level `telematics` object with the same 8 domains polled by `polestar-telemetry` (`availability`, `battery`, `exterior`, `health`, `odometer`, `parkingClimatization`, `location`, `preCleaning`) and the same JSON schema | **No** — 1 snapshot per domain (latest state only) |
| `chronos.json` | Charging & timers | 7 domains (`chargeLocations`, `overrideChargeTimer`, `globalChargeTimer`, `targetSoc`, `ampLimit`, `isAtChargeLocation`, `parkingClimateTimer`); `isAtChargeLocation` can be `[null]` and `overrideChargeTimer` is not currently polled by `polestar-telemetry` | **No** — 1 entry per domain (latest settings only) |
| `request_rvdc_<uuid>.xml` | Remote Vehicle Data Collection | Periodic UDS diagnostic snapshots across ECUs for the date range requested in the portal | **Yes** — daily/periodic ECU records, date-tagged |
| `request_dro_<uuid>.xml` | Diagnostic Readout (DRO) | Workshop / on-demand diagnostic readouts in the same `<Records>` XML wrapper (empty `<Records></Records>` when none occurred in the requested range) | Event-based (untested with populated records) |

### Why exports cannot backfill `telemetry.db`

- **Latest state only in `vts.json` and `chronos.json`:** the underlying `vts` and `chronos` services only retain the current state per domain, so the export contains the exact same single-snapshot view already returned by the live API.
- **Date-only granularity in `request_rvdc`:** records carry date-only `<Date>` tags (`YYYY-MM-DD`) with no per-snapshot time-of-day on most DIDs (the date range itself is chosen when requesting the export on the Polestar Data Portal).
- **No trips or charging curves:** `request_rvdc` contains no GPS coordinates, `usageMode` transitions, or charging power/rate streams.

What `request_rvdc_<uuid>.xml` *does* expose is diagnostic state that the Polestar Data Portal API omits — most notably the BMS **high-voltage battery State of Health (SoH)**, **per-cell voltages**, and odometer snapshots, which a longer export range may still be useful for tracking over time.

### `request_rvdc` file format

```xml
<Records>
  <Record>
    <Date>2026-01-15</Date>
    <RO><![CDATA[62F120...,62496D...,5902FF...]]></RO>
    <Type>RVDC</Type>
  </Record>
</Records>
```

Each `<RO>` payload is a comma-separated list of raw **UDS (ISO 14229)** hex responses from a single ECU:

- **`62 <DID> <payload>`** — positive response to `ReadDataByIdentifier` (`0x22`), where `<DID>` is a 4-hex-digit Data Identifier. Every block starts with `62F120...`, which carries the ECU's software/part number and identifies the source ECU (important because DIDs are ECU-scoped: the same DID can mean completely different things on two ECUs).
- **`59 02|03|04|06 ...`** — positive response to `ReadDTCInformation` (`0x19`), containing stored diagnostic trouble codes (DTCs) and freeze frames.

### Notable RVDC DIDs

| DID | ECU | Decoding | Meaning & notes | Source |
|---|---|---|---|---|
| `496D` | BECM | `uint32 / 100` (`%`) | HV battery State of Health — **not exposed** by the Polestar Data Portal API | [OBDb/Polestar-2](https://github.com/OBDb/Polestar-2) |
| `4803` | BECM | `uint16` (`V`) | HV battery pack voltage | [OBDb/Polestar-2](https://github.com/OBDb/Polestar-2) |
| `4806` | BECM | `N × uint16`, `raw / 10000` (`V`) | Per-cell HV voltages in 0.1 mV steps (108 cells on the 78/82 kWh pack; sum matches `4803`) | Observed |
| `480E` | BECM | `1` status byte + `N × uint16`, `raw / 100` (`%`) | Per-cell HV SoH (minimum cell matches `496D`) | Observed |
| `DB92` | BECM | ASCII string | HV battery pack serial number | Observed |
| `DD01` / `61BB` | BECM, CEM, etc. / DIM | `uint24` (`km`) | Odometer | [OBDb/Polestar-2](https://github.com/OBDb/Polestar-2) |
| `D906` | DIM | `uint24` (`km`) | Odometer at last service | [OBDb/Polestar-2](https://github.com/OBDb/Polestar-2) |
| `D903` | DIM | `3 × uint16` (`km`, days, hours) | Distance, days, and motor hours since last service | [OBDb/Polestar-2](https://github.com/OBDb/Polestar-2) |
| `4028` | CEM / 12 V BMS | `uint16 / 10` (`%`) | 12 V auxiliary battery State of Charge | [OBDb/Polestar-2](https://github.com/OBDb/Polestar-2) |
| `4025` | CEM / 12 V BMS | `uint16 - 511` (`mA`) | 12 V average static standby current | [OBDb/Polestar-2](https://github.com/OBDb/Polestar-2) |
| `D903` | IHU | Hex-encoded UTF-8 JSON (null-padded) | Recent drive-cycle UTC timestamps (`startDriveCycle` / `stopDriveCycle`) and cellular/Wi-Fi connectivity events (differs from DIM `D903`) | Observed |
| `4659`, `469B` | TCAM | Hex-encoded UTF-8 JSON (null-padded) | Cellular registration reject codes and APN ping diagnostics | Observed |

> [!NOTE]
> All multi-byte integers are big-endian. "Observed" entries were inferred from raw UDS responses and verified against pack/cell invariants (`sum(4806) ≈ 4803`, `min(480E) ≈ 496D`), but are not documented in OBDb.

## Journey Log export (in-car app)

The in-car **Journey Log** app on Android Automotive OS emails a `.csv` and `.xlsx` attachment on export. There is no consumer API, and the export does not include GPX, KML, GeoJSON, intermediate waypoints, or route polylines — only trip summaries with start and end coordinates.

### Format and columns

The `.csv` (UTF-8 with BOM, quoted fields) and `.xlsx` (single sheet `Trips`, no hidden sheets) contain identical 17-column tables, one row per logged trip:

| Columns | Format / precision | vs. Data Portal snapshots |
|---|---|---|
| `Start Date`, `End Date` | Local wall-clock `"YYYY-MM-DD, HH:MM"` (no seconds, no timezone offset) | Coarser than UTC epoch events; ambiguous during DST fall-back |
| `Start Address`, `End Address` | Pre-reverse-geocoded street addresses | Not provided by the Data Portal API |
| `Start Latitude`, `Start Longitude`, `End Latitude`, `End Longitude` | 8 decimal places (endpoints only, no route trail) | Present on every logged trip, unlike parked-only snapshots that can miss an endpoint |
| `Start Odometer`, `End Odometer`, `Distance in KM` | Integer km (`Distance in KM == End Odometer - Start Odometer`) | Coarser than `odometerMeters` |
| `Consumption in Kwh` | Measured trip energy to `0.001 kWh` (1 Wh) | **Not exposed** by the Data Portal API (which forces SoC-delta estimates) |
| `SOC Source`, `SOC Destination` | Integer `%` | Same resolution as `batteryChargeLevelPercentage` |
| `Category`, `Trip Type`, `Comments` | Tags (e.g. `Uncategorized`, `SINGLE`) and free-text notes | Not provided by the Data Portal API |

### Observed data-quality caveats

- **Missing trips and odometer gaps:** AAOS can suspend the background app, leaving substantial unlogged stretches (in a 10-day sample, roughly 35% of odometer distance was missing across multiple gaps).
- **Stuck end-timestamps:** an unclosed trip can stretch `End Date` to the start of the next drive hours later, distorting average speed and stay timelines.
- **Zero-distance micro-trips:** `0 km` rows can appear with tiny consumption values; `derive._trips_from_windows` intentionally drops zero-distance moves.
- **No charging sessions:** charging appears only indirectly as upward SoC jumps between consecutive trip rows.

### Import trade-offs for `polestar-telemetry`

- **What it improves:** real Wh-level trip energy (eliminates 1% SoC quantization error on short drives and `MIN_KM_FOR_ENERGY` blanks, and can empirically check `BATTERY_KWH`), start/end coordinates and street addresses (can fill missing `Path` endpoints or suggest `place_labels`), and partial historical backfill from before polling began.
- **Why it is not a replacement for polling:** it relies on manual email exports, drops trips, records no charging sessions, uses integer-km distances and tz-less minute timestamps, and can contain stuck durations. Merging rows cleanly would require fuzzy time/odometer matching and anomaly filtering.
- **Conclusion:** unsuitable as a primary trip source. It is only worth adding as an optional enrichment overlay (a side table like `session_costs` attaching measured `kwh` and missing endpoints or label suggestions to derived trips) or using one-off to sanity-check `BATTERY_KWH`.

### Alternatives for route tracks and automated telemetry

- **Car Stats Viewer** ([Ixam97/CarStatsViewer](https://github.com/Ixam97/CarStatsViewer), open-source AAOS app): reads live Wh-level energy, instantaneous power, speed, SoC, and GPS (`lat`/`lon`/`alt`) directly in the car and pushes JSON over an **HTTPS webhook** with Basic Auth: live readings every 5 s, drive points about every 100 m, or both, plus each finished charging session with its charge curve. **Supported:** the optional `webhook` service stores these ([setup](deployment.md#car-stats-viewer-webhook-optional), [stored fields](database.md#snapshot-domains)), though so far the dashboard shows them only as counts and raw payloads in the **Data** tab. The cleanest self-hosted path to real road polylines and measured trip energy without manual exports. Check the Play Edition vs. Legacy/test-track build limitations for your AAOS version.
- **ABRP (native AAOS app):** logs live GPS, elevation, and SoC via Iternio telemetry (cloud-hosted rather than self-hosted).
- **Google Maps Timeline:** records road traces independently of the car, with no vehicle energy or battery data.

## Privacy

Like `telemetry.db`, all export files (`vts.json`, `chronos.json`, `request_rvdc_*.xml`, `request_dro_*.xml`, and Journey Log `.csv`/`.xlsx` attachments) contain vehicle-identifying or personal data such as the VIN, street addresses, GPS coordinates, HV battery serial number, and timestamps. Keep export files out of git — place them in the gitignored `export/` directory if inspecting locally — and never pass addresses or coordinates into `stats.py` or period reports.

## Attribution

Signal definitions for `496D`, `4803`, `DD01`, `61BB`, `D903` (DIM), `D906`, `4028`, and `4025` are from [OBDb/Polestar-2](https://github.com/OBDb/Polestar-2) ([CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/), see [OBDb](https://github.com/OBDb)).
