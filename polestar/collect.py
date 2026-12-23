"""Poll telemetry and store snapshots in SQLite (deduped on metaEventId)."""

import argparse
import hashlib
import json
import os
import signal
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from . import backup, charging, config, freshness
from .client import DOMAINS, Client, PolestarClient, parse_retry_after
from .derive import CHARGING_STATES
from .insights import DRIVING_MODES

DB_PATH: str | None = None  # optional override (primarily for tests); normally resolved via config.load()["db_path"]
MAX_BACKOFF = 3600  # 1 hour cap for exponential backoff across 429 poll cycles


def db_path(cfg: config.Config | None = None) -> str:
    if DB_PATH is not None:
        return DB_PATH
    return (cfg if cfg is not None else config.load())["db_path"]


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
    stats TEXT NOT NULL         -- the aggregated JSON the report was written from
);

CREATE TABLE IF NOT EXISTS report_failures (
    week TEXT PRIMARY KEY,          -- period id whose report could not be written
    failed_at TEXT NOT NULL,
    error TEXT NOT NULL             -- which step failed, never data
);

CREATE TABLE IF NOT EXISTS report_schedule (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER,                -- NULL or 1 = on, 0 = off
    cadence TEXT,                   -- NULL = default "weekly", else daily/weekly/monthly/quarterly/yearly
    last_run_date TEXT,             -- local YYYY-MM-DD of last scheduled check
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

CREATE TABLE IF NOT EXISTS users (
    email TEXT PRIMARY KEY,         -- lowercased email allowed to sign in via OIDC
    is_admin INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,           -- UI-editable setting key (e.g. "timezone", "poll.interval")
    value TEXT NOT NULL,            -- JSON-encoded value
    updated_at TEXT NOT NULL
);
"""


def connect(path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    path = db_path() if path is None else path
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")  # collector writes while the dashboard reads
    db.executescript(SCHEMA)
    cols = {r[1] for r in db.execute("PRAGMA table_info(report_schedule)").fetchall()}
    if "cadence" not in cols:
        db.execute("ALTER TABLE report_schedule ADD COLUMN cadence TEXT")
    if "run_time" in cols:
        db.execute("ALTER TABLE report_schedule DROP COLUMN run_time")
    return db


def event_ts(data: dict[str, Any]) -> float:
    t = data.get("timestamp") or {}
    if "seconds" in t:
        return int(t["seconds"]) + t.get("nanos", 0) / 1e9
    return time.time()


def store(
    db: sqlite3.Connection,
    vin: str,
    domain: str,
    data: dict[str, Any],
    event_id: str | None = None,
    ts: float | None = None,
) -> bool:
    """Insert a snapshot; returns True if it was new. `event_id` and `ts` default to the Polestar fields."""
    # without an event id, dedupe on the content: a time-based id would insert the same payload on every poll
    event_id = (
        event_id
        or data.get("metaEventId")
        or hashlib.sha1(json.dumps(data, sort_keys=True).encode(), usedforsecurity=False).hexdigest()
    )
    cur = db.execute(
        "INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?,?,?)",
        (vin, domain, event_id, event_ts(data) if ts is None else ts, data.get("metaReceivedAt"), json.dumps(data)),
    )
    return cur.rowcount == 1


def _safe_path(request: httpx.Request | None) -> str:
    """URL path with any VIN segment after /vehicles/ redacted."""
    path = request.url.path if request is not None else ""
    parts = path.split("/")
    for i, part in enumerate(parts):
        if part == "vehicles" and i + 1 < len(parts) and parts[i + 1]:
            parts[i + 1] = "<vin>"
    return "/".join(parts)


def _http_error_detail(response: httpx.Response, redact: str | None = None) -> str:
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


def _format_error(exc: Exception) -> str:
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


def backoff_seconds(base: float, streak: int, retry_after: float | None = None) -> float:
    """Wait time after `streak` (>= 1) consecutive 429 cycles: exponential backoff, at least Retry-After."""
    wait = min(base * (2**streak), max(MAX_BACKOFF, base))
    return max(wait, retry_after) if retry_after is not None else wait


def collect_once(client: Client, db: sqlite3.Connection) -> dict[str, int]:
    """Poll every domain once. A failing domain (HTTP error, timeout) is skipped so the others still
    get stored, except HTTP 429 which stops the cycle immediately; whatever was fetched is committed."""
    new = {}
    fetched = False
    target = config.load()["vin"]
    try:
        vins = [target] if target else client.vehicles()["data"]
        for v in vins:
            vin = v if isinstance(v, str) else v["vin"]
            for domain in DOMAINS:
                try:
                    data = client.telemetry(vin, domain)["data"]
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 429:  # rate-limited: stop the cycle so the loop can back off
                        detail = _http_error_detail(e.response, redact=vin)
                        print(f"{domain}: HTTP 429{f' ({detail})' if detail else ''}", flush=True)
                        raise
                    if (
                        e.response.status_code != 404
                    ):  # 404 = the car has no data for this domain (e.g. charge locations)
                        detail = _http_error_detail(e.response, redact=vin)
                        print(f"{domain}: HTTP {e.response.status_code}{f' ({detail})' if detail else ''}", flush=True)
                    continue
                except httpx.HTTPError as e:  # timeout, connection reset: skip this domain only
                    print(f"{domain}: {type(e).__name__}", flush=True)
                    continue
                fetched = True
                new[domain] = new.get(domain, 0) + store(db, vin, domain, data)
    finally:
        if fetched:  # "the API answered", not "something changed": a parked car sends no new events for hours
            db.execute(
                "INSERT INTO poll_status VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET last_ok = excluded.last_ok",
                (time.time(),),
            )
        db.commit()
    return new


def is_active(db: sqlite3.Connection, vin: str | None = None) -> bool:
    """True while the car is being driven or DC charging (latest events); AC charging uses the idle interval."""
    v = config.resolve_vin(db, vin)
    if v is None:
        return False
    batt = charging.latest_payload(db, "battery", v) or {}
    if batt.get("chargingStatusV2") in CHARGING_STATES and batt.get("chargingType") != "CHARGING_TYPE_AC":
        return True
    return (charging.latest_payload(db, "availability", v) or {}).get("usageMode") in DRIVING_MODES


def run(
    client: Client,
    db: sqlite3.Connection,
    interval: int | None = None,
    interval_active: int | None = None,
    once: bool = False,
    stop: threading.Event | None = None,
) -> None:
    stale = False
    last_freshness = 0.0
    streak = 0
    ok = False  # last cycle got data from the API
    while True:
        was_ok, ok = ok, False
        cfg = config.load()  # re-read each cycle so edits apply without a restart
        if sync_config := getattr(client, "sync_config", None):  # only the real client follows config edits
            sync_config(cfg["polestar"])
        idle = interval or cfg["interval"]
        active = interval_active or cfg["interval_active"]
        stamp = datetime.now(UTC).strftime("%H:%M:%S")
        if not getattr(client, "configured", True):
            msg = (
                "missing Polestar API credentials: set POLESTAR_APP_ID and POLESTAR_SECRET "
                "(or configure them in the dashboard Settings tab)"
            )
            if once:
                raise ValueError(msg)
            print(stamp, "waiting for credentials:", msg, flush=True)
            time.sleep(idle)
            continue
        wait = None
        try:
            counts = collect_once(client, db)
            ok = bool(counts)  # empty when every domain failed
            new = {domain: n for domain, n in counts.items() if n}
            if new or not (was_ok and ok):  # a parked car adds nothing for hours: skip those cycles
                print(stamp, "new rows:", new or "none", flush=True)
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
        except (httpx.HTTPError, sqlite3.Error, KeyError, ValueError) as e:  # keep polling through a bad cycle
            print(stamp, "error:", _format_error(e), flush=True)
        if once:
            break
        mono = time.monotonic()
        if last_freshness == 0.0 or mono - last_freshness >= 300:
            stale = freshness.check_and_notify(db, cfg, stale)
            last_freshness = mono
        bcfg = cfg["backup"]
        backup_dir = bcfg["dir"]
        if backup_dir:
            keep = bcfg["keep"]
            interval_h = bcfg["interval_hours"]
            path = db_path(cfg)
            if keep > 0 and Path(path).exists() and backup.is_due(backup_dir, interval_hours=interval_h):
                try:
                    out, _ = backup.backup_db(path, backup_dir, keep=keep)
                    print(stamp, "backup written:", out.name, flush=True)
                except (OSError, sqlite3.Error) as e:
                    freshness.notify(
                        "Polestar backup failed",
                        f"database backup failed ({type(e).__name__})",
                        url=cfg["alerts"]["notify_url"],
                    )
        try:
            from . import report

            rep = report.maybe_run_scheduled(db, cfg, notify=freshness.notify)
            if rep:
                gen = [r["period"] for r in rep["results"] if r["status"] == "generated"]
                failed = [r["period"] for r in rep["results"] if r["status"] == "failed"]
                if gen or failed:
                    print(
                        stamp,
                        "scheduled reports:",
                        f"generated={gen}" if gen else "",
                        f"failed={failed}" if failed else "",
                        flush=True,
                    )
        except (RuntimeError, sqlite3.Error, ValueError) as e:
            print(stamp, "report scheduler error:", _format_error(e), flush=True)
        delay = wait if wait is not None else (active if is_active(db) else idle)
        if stop is None:
            time.sleep(delay)
        elif stop.wait(delay):
            break


def main() -> None:
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    ap.add_argument(
        "--interval", type=int, help="seconds between polls when idle or AC charging (overrides config.toml)"
    )
    ap.add_argument("--interval-active", type=int, help="seconds while driving or DC charging (overrides config.toml)")
    args = ap.parse_args()

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    client = PolestarClient(allow_unconfigured=True) if args.loop else PolestarClient()
    run(
        client,
        connect(),
        interval=args.interval,
        interval_active=args.interval_active,
        once=args.once,
        stop=stop,
    )


if __name__ == "__main__":
    main()
