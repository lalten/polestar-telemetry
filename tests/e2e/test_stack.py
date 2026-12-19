"""Headless Docker Compose E2E tests against the shipped docker-compose.yml."""

import gzip
import json
import sqlite3
import subprocess
import time

import httpx
import pytest

from .mock_server import VIN

pytestmark = pytest.mark.e2e


def _mock_requests(stack):
    r = httpx.get(f"{stack.mock_url}/_mock/requests", timeout=5)
    r.raise_for_status()
    return r.json()


def _wait_for_poll_cycles(stack, count=2, timeout=30):
    deadline = time.monotonic() + timeout
    target = f"/v1/vehicles/{VIN}/telemetry/availability"
    while time.monotonic() < deadline:
        reqs = _mock_requests(stack)
        if sum(1 for req in reqs if req["path"] == target) >= count:
            return reqs
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {count} poll cycles against {target}")


def _wait_for_path(stack, path, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        reqs = _mock_requests(stack)
        if any(req["path"] == path for req in reqs):
            return reqs
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for mock request to {path}")


def test_services_healthy(stack):
    res = stack.compose("ps", "--format", "json")
    rows = [json.loads(line) for line in res.stdout.strip().splitlines() if line.strip()]
    by_service = {r["Service"]: r for r in rows}

    for name in ("mock", "collector", "app"):
        assert name in by_service, f"missing service {name}: {by_service}"
        assert by_service[name]["State"] == "running", by_service[name]
        assert by_service[name]["Health"] == "healthy", by_service[name]

    health = httpx.get(f"{stack.app_url}/_stcore/health", timeout=5)
    assert health.status_code == 200


def test_collector_polls_wal_and_freshness(stack):
    reqs = _wait_for_poll_cycles(stack, count=2)
    paths = [req["path"] for req in reqs]

    assert "/token" in paths
    assert "/v1/vehicles" in paths
    assert f"/v1/vehicles/{VIN}/charging/charge-locations" in paths  # 404 skipped silently
    assert f"/v1/vehicles/{VIN}/telemetry/battery" in paths
    assert f"/v1/vehicles/{VIN}/telemetry/odometer" in paths

    probe = stack.exec(
        "collector",
        "python",
        "-c",
        (
            "import json, sqlite3; "
            "db = sqlite3.connect('/data/telemetry.db'); "
            "mode = db.execute('PRAGMA journal_mode').fetchone()[0]; "
            "ids = sorted(r[0] for r in db.execute('SELECT event_id FROM snapshots')); "
            "last_ok = db.execute('SELECT last_ok FROM poll_status WHERE id = 1').fetchone(); "
            "print(json.dumps({'mode': mode, 'ids': ids, 'last_ok': last_ok[0] if last_ok else None}))"
        ),
    )
    info = json.loads(probe.stdout)
    assert info["mode"].lower() == "wal"
    for event_id in ("bat-1", "bat-2", "odo-1", "odo-2", "avail-1", "avail-2", "loc-1", "loc-2"):
        assert event_id in info["ids"], info["ids"]
    assert info["last_ok"] is not None

    fresh = stack.exec("collector", "python", "-m", "polestar.freshness")
    age = int(fresh.stdout.strip())
    assert age >= 0

    check = stack.exec("collector", "python", "-m", "polestar.freshness", "--check", check=False)
    assert check.returncode == 0


def test_heartbeat_and_automatic_backup(stack, tmp_path):
    _wait_for_poll_cycles(stack, count=1)
    _wait_for_path(stack, "/heartbeat")

    deadline = time.monotonic() + 15
    info = None
    while time.monotonic() < deadline:
        probe = stack.exec(
            "collector",
            "python",
            "-c",
            (
                "import json, os, pathlib, stat; "
                "d = pathlib.Path('/data/backups'); "
                "files = sorted(d.glob('telemetry-*.db.gz')) if d.is_dir() else []; "
                "print(json.dumps({"
                "'dir_mode': oct(stat.S_IMODE(d.stat().st_mode)) if d.is_dir() else None, "
                "'files': [{'name': f.name, 'mode': oct(stat.S_IMODE(f.stat().st_mode))} for f in files]"
                "}))"
            ),
        )
        info = json.loads(probe.stdout)
        if info["files"]:
            break
        time.sleep(0.5)

    assert info and info["files"], f"no automatic backup found: {info}"
    assert info["dir_mode"] == "0o700", info
    assert info["files"][0]["mode"] == "0o600", info

    streamed = stack.exec("collector", "python", "-m", "polestar.backup", "--stdout", text=False)
    db_file = tmp_path / "backup.db"
    db_file.write_bytes(gzip.decompress(streamed.stdout))
    with sqlite3.connect(db_file) as db:
        count = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert count >= 4


def test_report_generation_and_privacy(stack):
    _wait_for_poll_cycles(stack, count=2)

    gen = stack.exec("collector", "python", "-m", "polestar.report", "--generate", "--period", "2026-W01")
    assert "stored 2026-W01" in gen.stdout

    probe = stack.exec(
        "collector",
        "python",
        "-c",
        (
            "import json, sqlite3; "
            "db = sqlite3.connect('/data/telemetry.db'); "
            "row = db.execute(\"SELECT week, model, markdown FROM reports WHERE week = '2026-W01'\").fetchone(); "
            "print(json.dumps({'row': row}))"
        ),
    )
    row = json.loads(probe.stdout)["row"]
    assert row is not None
    assert row[0] == "2026-W01"
    assert "Solid week on the road" in row[2]

    reqs = _mock_requests(stack)
    llm_reqs = [r for r in reqs if r["method"] == "POST" and r["path"] == "/v1/chat/completions"]
    assert len(llm_reqs) == 1
    body = llm_reqs[0]["body"]
    for forbidden in (VIN, "57.695", "11.94", "57.7089", "11.9746"):
        assert forbidden not in body, f"sensitive value {forbidden!r} leaked to LLM prompt"


def test_app_graceful_shutdown_cleans_secrets_file(stack, tmp_path):
    probe = stack.exec(
        "app",
        "python",
        "-c",
        (
            "import json, pathlib, stat; "
            "files = sorted(pathlib.Path('/tmp').glob('polestar-streamlit-secrets-*.toml')); "
            "print(json.dumps([{'name': f.name, 'mode': oct(stat.S_IMODE(f.stat().st_mode))} for f in files]))"
        ),
    )
    files = json.loads(probe.stdout)
    assert len(files) == 1, files
    assert files[0]["mode"] == "0o600", files

    cid = stack.compose("ps", "-a", "-q", "app").stdout.strip()
    assert cid
    stop = stack.compose("stop", "app")
    assert stop.returncode == 0

    exit_code = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.ExitCode}}", cid],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert exit_code == "0", f"app exited with code {exit_code}"

    copied = tmp_path / "app-tmp"
    subprocess.run(["docker", "cp", f"{cid}:/tmp", str(copied)], check=True)
    leftovers = list(copied.glob("polestar-streamlit-secrets-*.toml"))
    assert leftovers == [], f"secrets file not cleaned up: {leftovers}"
