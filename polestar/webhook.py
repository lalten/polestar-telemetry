"""Receive Car Stats Viewer webhook POSTs (API 2.x) and store them as snapshots.

Car Stats Viewer (github.com/Ixam97/CarStatsViewer) runs on the car's infotainment and POSTs JSON with
Basic Auth: a real-time sample every few seconds, plus queued driving points (about every 100 m) and
finished charging sessions. It treats any answer but HTTP 200 as a failure and resends its queue, so
every row is keyed to dedupe. The body carries no VIN: rows go to POLESTAR_VIN, else the first stored VIN.
Served by Starlette on uvicorn; SQLite work runs in worker threads, off the event loop.
"""

import argparse
import base64
import hmac
import json
import sqlite3
from contextlib import closing
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import collect, config

LIVE, POINT, CHARGE = "carStatsViewer", "carStatsViewerPoint", "carStatsViewerCharge"
PORT = 8502
MAX_BODY = 16 * 1024 * 1024  # a charging session carries all its charging points


def _ms(obj: dict[str, Any], key: str) -> float:
    v = obj.get(key)
    if isinstance(v, bool) or not isinstance(v, int | float):
        raise ValueError(f"{key}: epoch time in ms expected")
    return v


def rows(payload: object) -> list[tuple[str, str, float, dict[str, Any]]]:
    """(domain, event_id, ts, data) for each snapshot in one webhook body; ValueError if it is malformed."""
    if not isinstance(payload, dict) or not str(payload.get("apiVersion", "")).startswith("2."):
        raise ValueError("Car Stats Viewer API 2.x JSON object expected")
    points = payload.get("drivingPoints") or []
    sessions = payload.get("chargingSessions") or []
    if not (isinstance(points, list) and isinstance(sessions, list)):
        raise ValueError("drivingPoints and chargingSessions must be lists")
    if not all(isinstance(x, dict) for x in points + sessions):
        raise ValueError("drivingPoints and chargingSessions must hold objects")
    # abrpPackage is a debug copy of the ABRP request, including the ABRP token and API key: never stored
    live = {k: v for k, v in payload.items() if k not in ("drivingPoints", "chargingSessions", "abrpPackage")}
    t = _ms(payload, "timestamp")
    out = [(LIVE, str(t), t / 1000, live)]
    for p in points:
        t = _ms(p, "driving_point_epoch_time")
        out.append((POINT, str(t), t / 1000, p))
    for s in sessions:
        # a session merged with one < 5 min later is resent with the same start and a later end: keep each version
        t = _ms(s, "start_epoch_time")
        out.append((CHARGE, f"{t}-{s.get('end_epoch_time')}", t / 1000, s))
    return out


def ingest(db: sqlite3.Connection, vin: str, payload: object) -> dict[str, int]:
    """Store one webhook body (all or nothing); returns the new rows per domain."""
    new = {}
    for domain, event_id, ts, data in rows(payload):
        new[domain] = new.get(domain, 0) + collect.store(db, vin, domain, data, event_id=event_id, ts=ts)
    db.commit()
    return new


def authorized(header: str | None, username: str, password: str) -> bool:
    """True if an `Authorization: Basic` header carries exactly this username and password."""
    if not (header and header.startswith("Basic ")):
        return False
    try:
        given = base64.b64decode(header.removeprefix("Basic ").strip(), validate=True)
    except ValueError:  # bad base64, or non-ASCII header bytes
        return False
    return hmac.compare_digest(given, f"{username}:{password}".encode())


def _error(code: int, message: str) -> JSONResponse:
    print(f"webhook: HTTP {code}: {message}", flush=True)  # successful posts arrive every few seconds: not logged
    headers = {"WWW-Authenticate": 'Basic realm="carstatsviewer"'} if code == 401 else None
    return JSONResponse({"error": message}, code, headers=headers)


def _store(cfg: config.Config, payload: object) -> dict[str, int] | None:
    """Write one validated body (runs in a worker thread); None while no VIN is known."""
    with closing(collect.connect(collect.db_path(cfg))) as db:
        vin = config.resolve_vin(db, cfg["vin"])
        return None if vin is None else ingest(db, vin, payload)


async def receive(request: Request) -> JSONResponse:
    cfg = await run_in_threadpool(config.load)  # reads UI overrides from SQLite
    creds = cfg["carstatsviewer"]
    if not (creds["username"] and creds["password"]):  # fail closed
        return _error(503, "set CARSTATSVIEWER_USERNAME and CARSTATSVIEWER_PASSWORD (or in the dashboard Settings tab)")
    if not authorized(request.headers.get("authorization"), creds["username"], creds["password"]):
        return _error(401, "unauthorized")
    try:
        length = int(request.headers.get("content-length", ""))
    except ValueError:
        return _error(411, "Content-Length required")
    if not 0 < length <= MAX_BODY:  # checked before reading; the server enforces the declared length
        return _error(413, f"body must be 1 to {MAX_BODY} bytes")
    try:
        payload = json.loads(await request.body())
        # answer only after the commit: a 200 makes the app drop its queue
        new = await run_in_threadpool(_store, cfg, payload)  # ingest validates all rows before the first insert
    except ValueError as e:
        return _error(400, str(e)[:200])
    except sqlite3.Error as e:
        return _error(503, f"database unavailable ({type(e).__name__})")
    if new is None:  # not 200, so the app keeps its queue until a VIN is known
        return _error(503, "no VIN yet: set POLESTAR_VIN or let the collector poll once")
    return JSONResponse({"new": new})


async def health(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


app = Starlette(routes=[Route("/health", health), Route("/{path:path}", receive, methods=["POST"])])


def main() -> None:
    ap = argparse.ArgumentParser(description="Car Stats Viewer webhook receiver")
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    collect.connect().close()  # create the schema, and fail now on a bad DB path
    # internet-facing: cap open requests (extra ones get 503, which the app retries)
    uvicorn.run(app, host=args.host, port=PORT, access_log=False, limit_concurrency=16)


if __name__ == "__main__":
    main()
