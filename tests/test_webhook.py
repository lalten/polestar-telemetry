import asyncio
import base64
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from polestar import collect, webhook
from polestar.collect import connect

VIN = "TESTVIN0123456789"
T0 = 1_700_000_000_000  # epoch ms


def body(**extra: Any) -> dict[str, Any]:
    """A synthetic API 2.1 body as Car Stats Viewer sends it (no real values)."""
    return {
        "apiVersion": "2.1",
        "appVersion": "0.27.0",
        "timestamp": T0,
        "speed": 12.5,
        "power": 21_000_000,
        "selectedGear": "D",
        "ignitionState": "On",
        "chargePortConnected": False,
        "batteryLevel": 50_000,
        "stateOfCharge": 0.64,
        "ambientTemperature": 8,
        **extra,
    }


POINTS = [
    {"driving_point_epoch_time": T0 - 9_000, "energy_delta": 20.1, "distance_delta": 100.2, "state_of_charge": 0.64},
    {"driving_point_epoch_time": T0, "energy_delta": 19.8, "distance_delta": 99.7, "state_of_charge": 0.64},
]
SESSION = {"charging_session_id": 3, "start_epoch_time": T0, "end_epoch_time": T0 + 600_000, "charged_energy": 5000.0}


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    return connect(str(tmp_path / "t.db"))


def test_ingest_splits_dedupes_and_drops_abrp_secrets(db: sqlite3.Connection) -> None:
    b = body(drivingPoints=POINTS, chargingSessions=[SESSION], abrpPackage='{"token": "x", "api_key": "y"}')
    assert webhook.ingest(db, VIN, b) == {webhook.LIVE: 1, webhook.POINT: 2, webhook.CHARGE: 1}
    live, ts = db.execute("SELECT payload, ts FROM snapshots WHERE domain = ?", (webhook.LIVE,)).fetchone()
    assert ts == T0 / 1000 and "abrpPackage" not in json.loads(live) and "drivingPoints" not in json.loads(live)
    # a resend after a lost 200 stores nothing new
    assert webhook.ingest(db, VIN, b) == {webhook.LIVE: 0, webhook.POINT: 0, webhook.CHARGE: 0}
    # a merged session comes back with the same start and a later end: kept as a new version
    merged = {**SESSION, "end_epoch_time": T0 + 900_000}
    assert webhook.ingest(db, VIN, body(timestamp=T0 + 1, chargingSessions=[merged]))[webhook.CHARGE] == 1


@pytest.mark.parametrize(
    "bad",
    [
        [],
        body(apiVersion="1.0"),
        body(timestamp=None),
        body(drivingPoints={"a": 1}),
        body(drivingPoints=[POINTS[0], "x"]),
        body(drivingPoints=POINTS + [{"energy_delta": 1}]),
        body(chargingSessions=[{"start_epoch_time": True}]),
    ],
)
def test_malformed_bodies_store_nothing(db: sqlite3.Connection, bad: object) -> None:
    with pytest.raises(ValueError):
        webhook.ingest(db, VIN, bad)
    assert db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 0


def test_http_auth_and_status_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("CARSTATSVIEWER_USERNAME", "CARSTATSVIEWER_PASSWORD", "POLESTAR_VIN", "DB_PATH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(collect, "DB_PATH", str(tmp_path / "t.db"))
    good = {"Authorization": "Basic " + base64.b64encode(b"car:s3cret").decode()}
    wrong = {"Authorization": "Basic " + base64.b64encode(b"car:nope").decode()}

    async def run() -> None:  # in-process ASGI calls, no sockets
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=webhook.app), base_url="http://t") as c:
            assert (await c.get("/health")).status_code == 200
            assert (await c.post("/", json=body(), headers=good)).status_code == 503  # unconfigured

            monkeypatch.setenv("CARSTATSVIEWER_USERNAME", "car")
            monkeypatch.setenv("CARSTATSVIEWER_PASSWORD", "s3cret")
            assert (await c.post("/", json=body())).status_code == 401
            assert (await c.post("/", json=body(), headers=wrong)).status_code == 401
            assert (await c.post("/", json=body(), headers={b"Authorization": b"Basic \xe9"})).status_code == 401
            assert (await c.post("/", content=b"{", headers=good)).status_code == 400
            assert (await c.post("/", json=body(), headers=good)).status_code == 503  # no VIN yet

            monkeypatch.setenv("POLESTAR_VIN", VIN)
            r = await c.post("/any/path", json=body(drivingPoints=POINTS), headers=good)
            assert r.status_code == 200  # exactly 200: anything else makes the app resend
            assert r.json() == {"new": {webhook.LIVE: 1, webhook.POINT: 2}}

    asyncio.run(run())
    assert connect(str(tmp_path / "t.db")).execute("SELECT DISTINCT vin FROM snapshots").fetchall() == [(VIN,)]
