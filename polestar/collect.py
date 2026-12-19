"""Poll telemetry and store snapshots in SQLite (deduped on metaEventId)."""
import argparse
import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime, timezone

import httpx

from . import backup, config, freshness
from .client import DOMAINS, PolestarClient, parse_retry_after
from .derive import CHARGING_STATES

DB_PATH = os.environ.get("DB_PATH", "data/telemetry.db")
MAX_BACKOFF = 3600  # 1 hour cap for exponential backoff across 429 poll cycles

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    vin TEXT NOT NULL,
    domain TEXT NOT NULL,
    event_id TEXT NOT NULL,
    ts REAL NOT NULL,          -- vehicle event time, epoch seconds
    received_at TEXT,
    payload TEXT NOT NULL,
    PRIMARY KEY (vin, domain, event_id)
);
CREATE INDEX IF NOT EXISTS snapshots_ts ON snapshots (vin, domain, ts);

CREATE TABLE IF NOT EXISTS reports (
    week TEXT PRIMARY KEY,      -- period id: week 2026-W46, month 2026-11, quarter 2026-Q4, year 2026
    created_at TEXT NOT NULL,
    model TEXT,
    markdown TEXT NOT NULL,
    stats TEXT NOT NULL,        -- the aggregated JSON the report was written from
    score INTEGER,              -- report grade, 1-10 (NULL until graded)
    score_note TEXT             -- the one-line reason for the grade
);

CREATE TABLE IF NOT EXISTS report_failures (
    week TEXT PRIMARY KEY,          -- period id whose report could not be written
    failed_at TEXT NOT NULL,
    error TEXT NOT NULL             -- which step failed, never data
);

CREATE TABLE IF NOT EXISTS report_schedule (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER,                -- NULL = use config/env default, 0 = off, 1 = on
    run_time TEXT,                  -- NULL = use config/env default, else local "HH:MM"
    last_run_date TEXT,             -- local YYYY-MM-DD of last daily scheduled check
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS session_costs (
    start_ts INTEGER PRIMARY KEY,   -- charge session start, epoch seconds UTC
    cost REAL NOT NULL,             -- total paid in EUR (energy and fees), replaces the estimate
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_locations (
    start_ts INTEGER PRIMARY KEY,   -- charge session start, epoch seconds UTC
    location TEXT NOT NULL,         -- where it really was: a config.toml location name (priced) or any label
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS place_labels (
    seed TEXT PRIMARY KEY,          -- the first parked position of a place, "lat,lon" rounded to 4 decimals
    label TEXT NOT NULL,            -- the name shown on the Path tab
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS poll_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_ok REAL NOT NULL           -- epoch seconds of the last poll that fetched data from the API
);

CREATE VIEW IF NOT EXISTS readings AS
SELECT b.vin, b.ts,
       json_extract(b.payload, '$.batteryChargeLevelPercentage') AS soc_pct,
       json_extract(b.payload, '$.estimatedDistanceToEmptyKm') AS range_km,
       json_extract(b.payload, '$.chargingStatusV2') AS charging_status,
       json_extract(b.payload, '$.chargingType') AS charging_type,
       json_extract(b.payload, '$.chargingPowerWatts') AS charging_power_w,
       json_extract(b.payload, '$.chargingCurrentAmps') AS charging_current_a,
       json_extract(b.payload, '$.averageEnergyConsumptionKwhPer100Km') AS avg_kwh_100km
FROM snapshots b WHERE b.domain = 'battery';
"""


def connect(path=DB_PATH):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")  # collector writes while the dashboard reads
    db.executescript(SCHEMA)
    # Columns added after a table was created: CREATE TABLE IF NOT EXISTS leaves existing tables as they are.
    have = {r[1] for r in db.execute("PRAGMA table_info(reports)")}
    for col, decl in (("score", "INTEGER"), ("score_note", "TEXT")):   # Claude's grade of the report (report.py)
        if col not in have:
            db.execute(f"ALTER TABLE reports ADD COLUMN {col} {decl}")
    return db


def event_ts(data):
    t = data.get("timestamp") or {}
    if "seconds" in t:
        return int(t["seconds"]) + t.get("nanos", 0) / 1e9
    return time.time()


def store(db, vin, domain, data):
    """Insert a snapshot; returns True if it was new."""
    # without an event id, dedupe on the content: a time-based id would insert the same payload on every poll
    event_id = data.get("metaEventId") or hashlib.sha1(json.dumps(data, sort_keys=True).encode()).hexdigest()
    cur = db.execute(
        "INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?,?,?)",
        (vin, domain, event_id, event_ts(data), data.get("metaReceivedAt"), json.dumps(data)),
    )
    return cur.rowcount == 1


def _safe_path(request):
    """URL path with any VIN segment after /vehicles/ redacted."""
    path = request.url.path if request is not None else ""
    parts = path.split("/")
    for i, part in enumerate(parts):
        if part == "vehicles" and i + 1 < len(parts) and parts[i + 1]:
            parts[i + 1] = "<vin>"
    return "/".join(parts)


def _http_error_detail(response, redact=None):
    """Extract a short, safe error summary from a JSON API error response (OAuth2 or M2M)."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    if isinstance(err, dict):
        code, msg = err.get("code"), err.get("message")
        parts = [str(p).strip() for p in (code, msg) if p]
    elif isinstance(err, str):
        desc = body.get("error_description")
        parts = [str(p).strip() for p in (err, desc) if p]
    else:
        return ""
    text = " ".join(": ".join(parts).split())
    if redact:
        text = text.replace(redact, "<vin>")
    return text[:200]


def _format_error(exc):
    """Concise, secret-free error description for collector logs."""
    if isinstance(exc, httpx.HTTPStatusError):
        req = exc.request
        where = f" {req.method} {_safe_path(req)}" if req is not None else ""
        detail = _http_error_detail(exc.response)
        suffix = f" ({detail})" if detail else ""
        return f"HTTP {exc.response.status_code}{where}{suffix}"
    if isinstance(exc, httpx.HTTPError):
        req = getattr(exc, "request", None)
        where = f" {req.method} {_safe_path(req)}" if req is not None else ""
        return f"{type(exc).__name__}{where}"
    msg = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {msg[:200]}" if msg else type(exc).__name__


def backoff_seconds(base, streak, retry_after=None):
    """Wait time after `streak` (>= 1) consecutive 429 cycles: exponential backoff, at least Retry-After."""
    wait = min(base * (2 ** streak), max(MAX_BACKOFF, base))
    return max(wait, retry_after) if retry_after is not None else wait


def collect_once(client, db):
    """Poll every domain once. A failing domain (HTTP error, timeout) is skipped so the others still
    get stored, except HTTP 429 which stops the cycle immediately; whatever was fetched is committed."""
    new = {}
    fetched = False
    target = config.load()["vin"]
    try:
        vins = [target] if target else client.vehicles()["data"]
        for vin in vins:
            vin = vin if isinstance(vin, str) else vin["vin"]
            for domain in DOMAINS:
                try:
                    data = client.telemetry(vin, domain)["data"]
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 429:   # rate-limited: stop the cycle so the loop can back off
                        detail = _http_error_detail(e.response, redact=vin)
                        print(f"{domain}: HTTP 429{f' ({detail})' if detail else ''}", flush=True)
                        raise
                    if e.response.status_code != 404:   # 404 = the car has no data for this domain (e.g. charge locations)
                        detail = _http_error_detail(e.response, redact=vin)
                        print(f"{domain}: HTTP {e.response.status_code}{f' ({detail})' if detail else ''}", flush=True)
                    continue
                except httpx.HTTPError as e:            # timeout, connection reset: skip this domain only
                    print(f"{domain}: {type(e).__name__}", flush=True)
                    continue
                fetched = True
                new[domain] = new.get(domain, 0) + store(db, vin, domain, data)
    finally:
        if fetched:   # "the API answered", not "something changed": a parked car sends no new events for hours
            db.execute("INSERT INTO poll_status VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET last_ok = excluded.last_ok",
                       (time.time(),))
        db.commit()
    return new


def is_active(db, vin=None):
    """True while the car is being driven or DC charging (latest events); AC charging uses the idle interval."""
    v = config.resolve_vin(db, vin)
    if v is None:
        return False
    batt = db.execute(
        "SELECT json_extract(payload, '$.chargingStatusV2'), json_extract(payload, '$.chargingType') "
        "FROM snapshots WHERE vin = ? AND domain = 'battery' ORDER BY ts DESC LIMIT 1",
        (v,),
    ).fetchone()
    if batt and batt[0] in CHARGING_STATES and batt[1] != "CHARGING_TYPE_AC":
        return True
    avail = db.execute(
        "SELECT json_extract(payload, '$.usageMode') FROM snapshots WHERE vin = ? AND domain = 'availability' ORDER BY ts DESC LIMIT 1",
        (v,),
    ).fetchone()
    return bool(avail and avail[0] in ("USAGE_MODE_DRIVING", "USAGE_MODE_ACTIVE", "USAGE_MODE_ENGINE_ON"))


def run(client, db, interval=None, interval_active=None, once=False):
    stale = False
    last_freshness = 0.0
    streak = 0
    while True:
        cfg = config.load()  # re-read each cycle so edits apply without a restart
        idle = interval or cfg["interval"]
        active = interval_active or cfg["interval_active"]
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
        wait = None
        try:
            print(stamp, "new rows:", collect_once(client, db), flush=True)
            streak = 0
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                streak += 1
                base = active if is_active(db) else idle
                retry_after = parse_retry_after(e.response.headers.get("Retry-After"))
                wait = backoff_seconds(base, streak, retry_after)
                detail = _format_error(e)
                msg = detail if once else f"{detail}, backing off {wait:.0f}s"
                print(stamp, "rate limited:", msg, flush=True)
            else:
                print(stamp, "error:", _format_error(e), flush=True)
        except (httpx.HTTPError, sqlite3.Error, KeyError, ValueError) as e:   # keep polling through a bad cycle
            print(stamp, "error:", _format_error(e), flush=True)
        if once:
            break
        mono = time.monotonic()
        if last_freshness == 0.0 or mono - last_freshness >= 300:
            stale = freshness.check_and_notify(db, cfg, stale)
            last_freshness = mono
        backup_dir = os.environ.get("BACKUP_DIR", "")
        if backup_dir:
            keep = int(os.environ.get("BACKUP_KEEP", "14"))
            interval_h = float(os.environ.get("BACKUP_INTERVAL_HOURS", "24"))
            if keep > 0 and os.path.exists(DB_PATH) and backup.is_due(backup_dir, interval_hours=interval_h):
                try:
                    out, _ = backup.backup_db(DB_PATH, backup_dir, keep=keep)
                    print(stamp, "backup written:", out.name, flush=True)
                except (OSError, sqlite3.Error) as e:
                    freshness.notify("Polestar backup failed", f"database backup failed ({type(e).__name__})")
        try:
            from . import report
            rep = report.maybe_run_scheduled(db, cfg, notify=freshness.notify)
            if rep:
                gen = [r["period"] for r in rep["results"] if r["status"] == "generated"]
                failed = [r["period"] for r in rep["results"] if r["status"] == "failed"]
                if gen or rep["graded"] or failed:
                    print(stamp, "scheduled reports:",
                          f"generated={gen}" if gen else "",
                          f"graded={rep['graded']}" if rep["graded"] else "",
                          f"failed={failed}" if failed else "", flush=True)
        except (RuntimeError, sqlite3.Error, ValueError) as e:
            print(stamp, "report scheduler error:", _format_error(e), flush=True)
        time.sleep(wait if wait is not None else (active if is_active(db) else idle))


def main():
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int, help="seconds between polls when idle or AC charging (overrides config.toml)")
    ap.add_argument("--interval-active", type=int, help="seconds while driving or DC charging (overrides config.toml)")
    args = ap.parse_args()

    run(PolestarClient(), connect(), interval=args.interval, interval_active=args.interval_active, once=args.once)


if __name__ == "__main__":
    main()
