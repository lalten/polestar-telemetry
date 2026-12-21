"""Docker Compose E2E checks executed inside the `e2e` service."""

import gzip
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import httpx

VIN = "E2EVIN00000000001"
APP_URL = "http://app:8501"
MOCK_URL = "http://mock:8080"
DB_PATH = Path("/data/telemetry.db")
BACKUP_DIR = Path("/data/backups")


T = TypeVar("T")


def mock_requests() -> list[dict[str, Any]]:
    r = httpx.get(f"{MOCK_URL}/_mock/requests", timeout=5)
    r.raise_for_status()
    return r.json()


def wait_until(predicate: Callable[[], T | None], desc: str, timeout: float = 30) -> T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {desc}")


# 1. App health
assert httpx.get(f"{APP_URL}/_stcore/health", timeout=5).status_code == 200
print("OK: app health")

# 2. Collector polling, WAL mode, and freshness
avail_path = f"/v1/vehicles/{VIN}/telemetry/availability"


def two_polls() -> list[dict[str, Any]] | None:
    reqs = mock_requests()
    return reqs if sum(1 for r in reqs if r["path"] == avail_path) >= 2 else None


reqs = wait_until(two_polls, "2 poll cycles")
paths = {req["path"] for req in reqs}
for expected in (
    "/token",
    "/v1/vehicles",
    f"/v1/vehicles/{VIN}/charging/charge-locations",
    f"/v1/vehicles/{VIN}/telemetry/battery",
    f"/v1/vehicles/{VIN}/telemetry/odometer",
):
    assert expected in paths, f"missing {expected}"

with sqlite3.connect(DB_PATH) as db:
    assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    ids = {r[0] for r in db.execute("SELECT event_id FROM snapshots")}
    for event_id in ("bat-1", "bat-2", "odo-1", "odo-2", "avail-1", "avail-2", "loc-1", "loc-2"):
        assert event_id in ids, ids
    last_ok = db.execute("SELECT last_ok FROM poll_status WHERE id = 1").fetchone()
    assert last_ok and last_ok[0] is not None

fresh = subprocess.run([sys.executable, "-m", "polestar.freshness"], capture_output=True, text=True, check=True)
assert int(fresh.stdout.strip()) >= 0
assert subprocess.run([sys.executable, "-m", "polestar.freshness", "--check"], check=False).returncode == 0
print("OK: collector polling, WAL, freshness")

# 3. Heartbeat and automatic/streamed backups
wait_until(lambda: any(r["path"] == "/heartbeat" for r in mock_requests()), "/heartbeat", timeout=15)
files = wait_until(
    lambda: sorted(BACKUP_DIR.glob("telemetry-*.db.gz")) if BACKUP_DIR.is_dir() else None,
    "automatic backup",
    timeout=15,
)
assert oct(stat.S_IMODE(BACKUP_DIR.stat().st_mode)) == "0o700"
assert oct(stat.S_IMODE(files[0].stat().st_mode)) == "0o600"

streamed = subprocess.run([sys.executable, "-m", "polestar.backup", "--stdout"], capture_output=True, check=True)
with tempfile.TemporaryDirectory() as td:
    backup_db = Path(td) / "backup.db"
    backup_db.write_bytes(gzip.decompress(streamed.stdout))
    with sqlite3.connect(backup_db) as db:
        assert db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] >= 4
print("OK: heartbeat and backups")

# 4. Report generation and privacy
gen = subprocess.run(
    [sys.executable, "-m", "polestar.report", "--generate", "--period", "2026-W01"],
    capture_output=True,
    text=True,
    check=True,
)
assert "stored 2026-W01" in gen.stdout
with sqlite3.connect(DB_PATH) as db:
    row = db.execute("SELECT markdown FROM reports WHERE week = '2026-W01'").fetchone()
assert row and "Solid week on the road" in row[0]

llm_reqs = [r for r in mock_requests() if r["method"] == "POST" and r["path"] == "/v1/chat/completions"]
assert len(llm_reqs) == 1
for forbidden in (VIN, "57.695", "11.94", "57.7089", "11.9746"):
    assert forbidden not in llm_reqs[0]["body"], f"sensitive value {forbidden!r} leaked to LLM prompt"
print("OK: report generation and privacy")

# 5. config.toml hot-reload, stale-data healthcheck, and alert privacy
config_path = Path("/data/config.toml")
try:
    httpx.post(f"{MOCK_URL}/_mock/fail", json={"fail": True}, timeout=5).raise_for_status()
    time.sleep(0.5)
    with sqlite3.connect(DB_PATH) as db:
        db.execute("UPDATE poll_status SET last_ok = ? WHERE id = 1", (time.time() - 7200,))
        db.commit()
    assert subprocess.run([sys.executable, "-m", "polestar.freshness", "--check"], check=False).returncode == 0

    config_path.write_text(
        "[alerts]\n"
        "stale_hours = 1\n"
        'heartbeat_url = "http://mock:8080/heartbeat"\n'
        'notify_url = "http://mock:8080/notify"\n'
    )
    assert subprocess.run([sys.executable, "-m", "polestar.freshness", "--check"], check=False).returncode == 1

    notify = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from polestar import collect, config, freshness; "
                "assert freshness.check_and_notify(collect.connect(), config.load(), was_stale=False) is True"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    reqs = mock_requests()
    assert any(r["path"] == "/heartbeat/fail" for r in reqs), "missing /heartbeat/fail ping"
    notify_reqs = [r for r in reqs if r["method"] == "POST" and r["path"] == "/notify"]
    assert notify_reqs, "missing /notify POST"
    for forbidden in (VIN, "57.695", "11.94", "57.7089", "11.9746"):
        assert forbidden not in notify_reqs[-1]["body"], f"sensitive value {forbidden!r} leaked in notify alert"
finally:
    config_path.unlink(missing_ok=True)
    httpx.post(f"{MOCK_URL}/_mock/fail", json={"fail": False}, timeout=5).raise_for_status()

reset_at = time.time()


def recovered() -> bool:
    with sqlite3.connect(DB_PATH) as db:
        row = db.execute("SELECT last_ok FROM poll_status WHERE id = 1").fetchone()
    return row is not None and row[0] >= reset_at


wait_until(recovered, "collector recovery after API outage", timeout=15)
assert subprocess.run([sys.executable, "-m", "polestar.freshness", "--check"], check=False).returncode == 0
print("OK: config hot-reload, stale alerting, recovery")

# 6. Car Stats Viewer webhook: Basic Auth, the collector's VIN without POLESTAR_VIN, resends deduplicated
WEBHOOK_URL = "http://webhook:8502"
csv_ms = int(time.time() * 1000)
csv_body = {
    "apiVersion": "2.1",
    "appVersion": "e2e",
    "timestamp": csv_ms,
    "stateOfCharge": 0.5,
    "drivingPoints": [{"driving_point_epoch_time": csv_ms, "energy_delta": 15.0, "distance_delta": 100.0}],
}
assert httpx.post(WEBHOOK_URL, json=csv_body, timeout=5).status_code == 401
for expected in (1, 0):  # the app resends whatever did not get a 200
    r = httpx.post(WEBHOOK_URL, json=csv_body, auth=("e2e-car", "e2e-webhook-password"), timeout=5)
    assert r.status_code == 200, r.text
    assert r.json() == {"new": {"carStatsViewer": expected, "carStatsViewerPoint": expected}}, r.text
with sqlite3.connect(DB_PATH) as db:
    vins = db.execute("SELECT DISTINCT vin FROM snapshots WHERE domain LIKE 'carStatsViewer%'").fetchall()
assert vins == [(VIN,)], vins
print("OK: Car Stats Viewer webhook")
