import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Never

import httpx
import pytest

from polestar import collect
from polestar.client import DOMAINS
from polestar.collect import connect, store

VIN = "TESTVIN0123456789"


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    return connect(str(tmp_path / "t.db"))


def count(db: sqlite3.Connection, domain: str | None = None) -> int:
    q, a = (
        ("SELECT COUNT(*) FROM snapshots WHERE domain = ?", (domain,))
        if domain
        else ("SELECT COUNT(*) FROM snapshots", ())
    )
    return db.execute(q, a).fetchone()[0]


class FakeClient:
    """Scripted telemetry: `behaviour[domain]` is a payload dict or an exception to raise."""

    def __init__(self, behaviour: Mapping[str, dict[str, Any] | Exception], vins: Sequence[str] = (VIN,)) -> None:
        self.behaviour, self.vins, self.polled = behaviour, list(vins), []
        self.vehicles_calls = 0

    def vehicles(self) -> dict[str, Any]:
        self.vehicles_calls += 1
        return {"data": self.vins}

    def telemetry(self, vin: str, domain: str) -> dict[str, Any]:
        self.polled.append((vin, domain))
        b = self.behaviour.get(domain, {"timestamp": {"seconds": 1000}, "metaEventId": f"{vin}-{domain}-1"})
        if isinstance(b, Exception):
            raise b
        return {"data": b}


def status_error(code: int, headers: dict[str, str] | None = None) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        "x",
        request=httpx.Request("GET", "http://t"),
        response=httpx.Response(code, headers=headers),
    )


def test_store_dedupes_on_meta_event_id(db: sqlite3.Connection) -> None:
    p = {"timestamp": {"seconds": 1000}, "metaEventId": "e1", "batteryChargeLevelPercentage": 50}
    assert store(db, VIN, "battery", p) is True
    assert store(db, VIN, "battery", dict(p)) is False
    assert count(db) == 1


def test_store_without_event_id_dedupes_on_content_not_on_time(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = {"batteryChargeLevelPercentage": 50}  # no id, no timestamp
    monkeypatch.setattr(collect.time, "time", lambda: 1.0)
    assert store(db, VIN, "battery", p) is True
    monkeypatch.setattr(collect.time, "time", lambda: 2.0)  # a later poll of the same payload
    assert store(db, VIN, "battery", dict(p)) is False
    assert store(db, VIN, "battery", {"batteryChargeLevelPercentage": 51}) is True


def test_collect_once_stores_every_domain_and_commits(db: sqlite3.Connection, tmp_path: Path) -> None:
    new = collect.collect_once(FakeClient({}), db)
    assert new == dict.fromkeys(DOMAINS, 1)
    assert count(connect(str(tmp_path / "t.db"))) == len(DOMAINS)  # visible from another connection: committed
    assert collect.collect_once(FakeClient({}), db) == dict.fromkeys(DOMAINS, 0)  # same events: nothing new


def test_404_is_skipped_silently_and_other_errors_are_logged(
    db: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    new = collect.collect_once(FakeClient({"chargeLocations": status_error(404), "health": status_error(500)}), db)
    assert "chargeLocations" not in new and "health" not in new
    out = capsys.readouterr().out
    assert "health: HTTP 500" in out and "chargeLocations" not in out


def test_timeout_on_one_domain_does_not_lose_the_others(db: sqlite3.Connection) -> None:
    new = collect.collect_once(FakeClient({"location": httpx.ReadTimeout("slow")}), db)
    assert "location" not in new and new["battery"] == 1


def test_rows_fetched_before_an_unexpected_error_are_still_committed(db: sqlite3.Connection, tmp_path: Path) -> None:
    with pytest.raises(KeyError):
        collect.collect_once(FakeClient({"exterior": {"metaEventId": "x"}, "health": KeyError("boom")}), db)
    assert count(connect(str(tmp_path / "t.db")), "battery") == 1


def put(db: sqlite3.Connection, domain: str, ts: float, **p: Any) -> None:
    store(db, VIN, domain, {"timestamp": {"seconds": ts}, "metaEventId": f"{domain}{ts}", **p})


def test_is_active_when_driving_or_dc_charging(db: sqlite3.Connection) -> None:
    assert not collect.is_active(db)
    put(db, "battery", 1, chargingStatusV2="CHARGING_STATUS_V2_CHARGING", chargingType="CHARGING_TYPE_AC")
    assert not collect.is_active(db)
    put(db, "battery", 2, chargingStatusV2="CHARGING_STATUS_V2_CHARGING", chargingType="CHARGING_TYPE_DC")
    assert collect.is_active(db)
    put(db, "battery", 3, chargingStatusV2="CHARGING_STATUS_V2_CHARGING")
    assert collect.is_active(db)
    put(db, "battery", 4, chargingStatusV2="CHARGING_STATUS_V2_CHARGING", chargingType="CHARGING_TYPE_NONE")
    assert collect.is_active(db)
    put(db, "battery", 5, chargingStatusV2="CHARGING_STATUS_V2_IDLE", chargingType="CHARGING_TYPE_DC")
    assert not collect.is_active(db)
    put(db, "availability", 6, usageMode="USAGE_MODE_DRIVING")
    assert collect.is_active(db)
    put(db, "battery", 7, chargingStatusV2="CHARGING_STATUS_V2_CHARGING", chargingType="CHARGING_TYPE_AC")
    assert collect.is_active(db)


def test_a_poll_that_fetches_data_records_the_time_even_when_nothing_is_new(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polestar import freshness

    assert freshness.age_seconds(db) is None  # before the first poll
    monkeypatch.setattr(collect.time, "time", lambda: 5000.0)
    collect.collect_once(FakeClient({}), db)
    assert freshness.age_seconds(db, now=5600) == 600
    collect.collect_once(FakeClient({}), db)  # same events again: nothing new, still a live poll
    assert db.execute("SELECT COUNT(*) FROM poll_status").fetchone()[0] == 1


def test_a_poll_where_everything_fails_does_not_count_as_fresh(db: sqlite3.Connection) -> None:
    from polestar import freshness

    collect.collect_once(FakeClient({d: status_error(500) for d in DOMAINS}), db)
    assert freshness.age_seconds(db) is None
    collect.collect_once(FakeClient({d: status_error(404) for d in DOMAINS}), db)
    assert freshness.age_seconds(db) is None


def test_collect_once_filters_vin_when_configured(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.toml"))
    vin2 = "TESTVIN9876543210"

    monkeypatch.setenv("POLESTAR_VIN", vin2)
    c1 = FakeClient({}, vins=[VIN, vin2])
    collect.collect_once(c1, db)
    assert c1.vehicles_calls == 0
    assert {v for v, _ in c1.polled} == {vin2}
    assert db.execute("SELECT DISTINCT vin FROM snapshots").fetchall() == [(vin2,)]

    monkeypatch.delenv("POLESTAR_VIN")
    c2 = FakeClient({}, vins=[VIN, vin2])
    collect.collect_once(c2, db)
    assert c2.vehicles_calls == 1
    assert {v for v, _ in c2.polled} == {VIN, vin2}
    assert {r[0] for r in db.execute("SELECT DISTINCT vin FROM snapshots")} == {VIN, vin2}


def test_is_active_isolates_vins(db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.toml"))
    monkeypatch.delenv("POLESTAR_VIN", raising=False)
    vin2 = "TESTVIN9876543210"
    store(
        db,
        VIN,
        "battery",
        {"timestamp": {"seconds": 10}, "metaEventId": "b1", "chargingStatusV2": "CHARGING_STATUS_V2_IDLE"},
    )
    store(
        db, vin2, "availability", {"timestamp": {"seconds": 20}, "metaEventId": "a2", "usageMode": "USAGE_MODE_DRIVING"}
    )
    db.commit()
    assert not collect.is_active(db)
    assert collect.is_active(db, vin=vin2)
    monkeypatch.setenv("POLESTAR_VIN", vin2)
    assert collect.is_active(db)


def test_format_error_oauth2_json() -> None:
    req = httpx.Request("POST", "https://pc-api.polestar.com/eu-north-1/data-portal/m2m/token")
    res = httpx.Response(
        401, json={"error": "invalid_client", "error_description": "Invalid client credentials"}, request=req
    )
    exc = httpx.HTTPStatusError("401", request=req, response=res)
    assert collect._format_error(exc) == (
        "HTTP 401 POST /eu-north-1/data-portal/m2m/token (invalid_client: Invalid client credentials)"
    )


def test_format_error_m2m_json() -> None:
    req = httpx.Request("GET", "https://pc-api.polestar.com/eu-north-1/data-portal/m2m/v1/vehicles")
    res = httpx.Response(
        403, json={"error": {"code": "AUTHZ_NO_BINDING", "message": "No VIN authorization binding"}}, request=req
    )
    exc = httpx.HTTPStatusError("403", request=req, response=res)
    assert collect._format_error(exc) == (
        "HTTP 403 GET /eu-north-1/data-portal/m2m/v1/vehicles (AUTHZ_NO_BINDING: No VIN authorization binding)"
    )


def test_format_error_redacts_vin_and_omits_non_json_body() -> None:
    req = httpx.Request(
        "GET", f"https://pc-api.polestar.com/eu-north-1/data-portal/m2m/v1/vehicles/{VIN}/telemetry/battery"
    )
    res = httpx.Response(502, text="<html><body>Bad Gateway</body></html>", request=req)
    exc = httpx.HTTPStatusError("502", request=req, response=res)
    formatted = collect._format_error(exc)
    assert formatted == "HTTP 502 GET /eu-north-1/data-portal/m2m/v1/vehicles/<vin>/telemetry/battery"
    assert VIN not in formatted
    assert "<html>" not in formatted


def test_format_error_non_status_httpx_and_value_error() -> None:
    timeout = httpx.ReadTimeout("timed out", request=httpx.Request("POST", "https://api.example/m2m/token"))
    assert collect._format_error(timeout) == "ReadTimeout POST /m2m/token"
    assert collect._format_error(ValueError("bad bool")) == "ValueError: bad bool"


def test_collect_once_logs_domain_error_detail_and_redacts_vin(
    db: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    req = httpx.Request(
        "GET", f"https://pc-api.polestar.com/eu-north-1/data-portal/m2m/v1/vehicles/{VIN}/telemetry/health"
    )
    res = httpx.Response(
        403, json={"error": {"code": "AUTHZ_VIN_UNAUTHORIZED", "message": f"VIN {VIN} rejected"}}, request=req
    )
    exc = httpx.HTTPStatusError("403", request=req, response=res)
    collect.collect_once(FakeClient({"health": exc}), db)
    out = capsys.readouterr().out
    assert "health: HTTP 403 (AUTHZ_VIN_UNAUTHORIZED: VIN <vin> rejected)" in out
    assert VIN not in out


def test_main_logs_detailed_http_status_error(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    req = httpx.Request("POST", "https://pc-api.polestar.com/eu-north-1/data-portal/m2m/token")
    res = httpx.Response(
        401, json={"error": "invalid_client", "error_description": "Invalid client credentials"}, request=req
    )
    exc = httpx.HTTPStatusError("401", request=req, response=res)

    class FailingClient:
        def vehicles(self) -> Never:
            raise exc

    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.toml"))
    monkeypatch.setattr(sys, "argv", ["collect", "--once"])
    monkeypatch.setattr(collect, "PolestarClient", FailingClient)
    monkeypatch.setattr(collect, "connect", lambda: db)
    collect.main()
    out = capsys.readouterr().out
    assert "error: HTTP 401 POST /eu-north-1/data-portal/m2m/token (invalid_client: Invalid client credentials)" in out


def test_429_stops_poll_cycle_immediately_and_commits_earlier_domains(
    db: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient({"odometer": status_error(429, {"Retry-After": "120"})})
    with pytest.raises(httpx.HTTPStatusError) as exc:
        collect.collect_once(client, db)
    assert exc.value.response.status_code == 429
    assert [d for _, d in client.polled] == ["battery", "odometer"]
    assert count(connect(str(tmp_path / "t.db")), "battery") == 1
    assert "odometer: HTTP 429" in capsys.readouterr().out


def test_429_on_first_domain_does_not_mark_fresh(db: sqlite3.Connection) -> None:
    from polestar import freshness

    client = FakeClient({"battery": status_error(429)})
    with pytest.raises(httpx.HTTPStatusError):
        collect.collect_once(client, db)
    assert [d for _, d in client.polled] == ["battery"]
    assert freshness.age_seconds(db) is None


def test_backoff_seconds() -> None:
    assert collect.backoff_seconds(300, 1) == 600
    assert collect.backoff_seconds(300, 2) == 1200
    assert collect.backoff_seconds(300, 3) == 2400
    assert collect.backoff_seconds(300, 4) == collect.MAX_BACKOFF
    assert collect.backoff_seconds(300, 10) == collect.MAX_BACKOFF
    assert collect.backoff_seconds(7200, 1) == 7200
    assert collect.backoff_seconds(300, 1, retry_after=900) == 900
    assert collect.backoff_seconds(300, 1, retry_after=5000) == 5000
    assert collect.backoff_seconds(300, 3, retry_after=10) == 2400


def test_run_respects_retry_after_and_backs_off_across_cycles(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polestar import client as client_mod

    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.delenv("POLESTAR_VIN", raising=False)
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    monkeypatch.delenv("ALERTS_HEARTBEAT_URL", raising=False)
    monkeypatch.delenv("ALERTS_NOTIFY_URL", raising=False)
    now = 1_700_000_000.0
    http_date = format_datetime(datetime.fromtimestamp(now + 950, tz=UTC), usegmt=True)
    monkeypatch.setattr(client_mod.time, "time", lambda: now)

    steps = iter(
        [
            FakeClient({"battery": status_error(429, {"Retry-After": "900"})}),
            FakeClient({"battery": status_error(429)}),
            FakeClient({"battery": status_error(429, {"Retry-After": "10"})}),
            FakeClient({}),
            FakeClient({"battery": status_error(429, {"Retry-After": http_date})}),
        ]
    )

    class SteppingClient:
        def vehicles(self) -> dict[str, Any]:
            self._cur = next(steps)
            return self._cur.vehicles()

        def telemetry(self, vin: str, domain: str) -> dict[str, Any]:
            return self._cur.telemetry(vin, domain)

    sleeps = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 5:
            raise StopIteration

    monkeypatch.setattr(collect.time, "sleep", fake_sleep)
    with pytest.raises(StopIteration):
        collect.run(SteppingClient(), db)

    assert sleeps[:4] == [900, 1200, 2400, 300]
    assert sleeps[4] == pytest.approx(950, abs=1.0)


def test_run_checks_scheduled_reports_and_survives_errors(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polestar import report

    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.delenv("POLESTAR_VIN", raising=False)
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    monkeypatch.delenv("ALERTS_HEARTBEAT_URL", raising=False)
    monkeypatch.delenv("ALERTS_NOTIFY_URL", raising=False)

    calls = []

    def fake_sched(d: sqlite3.Connection, cfg: dict[str, Any], notify: object = None) -> dict[str, Any]:
        calls.append(cfg["report"]["enabled"])
        if len(calls) == 1:
            raise RuntimeError("transient scheduler failure")
        return {"results": [{"period": "2026-W20", "status": "generated"}]}

    monkeypatch.setattr(report, "maybe_run_scheduled", fake_sched)
    sleeps = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise StopIteration

    monkeypatch.setattr(collect.time, "sleep", fake_sleep)
    with pytest.raises(StopIteration):
        collect.run(FakeClient({}), db)
    assert calls == [True, True]


def test_db_path_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "c.toml"
    cfg_path.write_text('db_path = "from-toml.db"\n')
    monkeypatch.setattr(collect, "DB_PATH", None)
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.delenv("DB_PATH", raising=False)
    assert collect.db_path() == "data/telemetry.db"

    monkeypatch.setenv("CONFIG_PATH", str(cfg_path))
    assert collect.db_path() == "from-toml.db"

    monkeypatch.setenv("DB_PATH", "from-env.db")
    assert collect.db_path() == "from-env.db"


def test_run_backup_uses_toml_config_and_respects_keep_zero(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "live.db"
    connect(str(db_file)).close()
    backup_dir = tmp_path / "bkp"
    cfg_path = tmp_path / "c.toml"
    cfg_path.write_text(f"""
db_path = "{db_file}"
[backup]
dir = "{backup_dir}"
keep = 1
interval_hours = 24
""")
    monkeypatch.setattr(collect, "DB_PATH", None)
    monkeypatch.setenv("CONFIG_PATH", str(cfg_path))
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    monkeypatch.delenv("BACKUP_KEEP", raising=False)
    monkeypatch.delenv("BACKUP_INTERVAL_HOURS", raising=False)
    monkeypatch.delenv("ALERTS_HEARTBEAT_URL", raising=False)
    monkeypatch.delenv("ALERTS_NOTIFY_URL", raising=False)

    monkeypatch.setattr(collect.time, "sleep", lambda _: (_ for _ in ()).throw(StopIteration))
    with pytest.raises(StopIteration):
        collect.run(FakeClient({}), db)
    assert len(list(backup_dir.glob("telemetry-*.db.gz"))) == 1

    # BACKUP_KEEP=0 in env overrides TOML keep = 1 and disables creating another backup.
    bkp_env = tmp_path / "bkp-env"
    monkeypatch.setenv("BACKUP_DIR", str(bkp_env))
    monkeypatch.setenv("BACKUP_KEEP", "0")
    with pytest.raises(StopIteration):
        collect.run(FakeClient({}), db)
    assert not bkp_env.exists()


def test_run_stops_immediately_when_stop_event_set(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import threading

    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("BACKUP_DIR", "")
    monkeypatch.setenv("ALERTS_HEARTBEAT_URL", "")
    monkeypatch.setenv("ALERTS_NOTIFY_URL", "")
    stop = threading.Event()
    stop.set()
    collect.run(FakeClient({}), db, interval=3600, stop=stop)


def test_run_logs_an_empty_cycle_only_at_start_and_around_failures(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("BACKUP_DIR", "")
    monkeypatch.setenv("ALERTS_HEARTBEAT_URL", "")
    monkeypatch.setenv("ALERTS_NOTIFY_URL", "")
    empty = {"battery": 0, "odometer": 0}
    timeout = httpx.ReadTimeout("x", request=httpx.Request("GET", "http://t/token"))
    cycles = iter([empty, empty, {"battery": 1, "odometer": 0}, empty, timeout, empty, empty, {}, {}, empty, empty])

    def fake_collect(*_: object) -> dict[str, int]:
        cycle = next(cycles)  # StopIteration ends the loop
        if isinstance(cycle, Exception):
            raise cycle
        return cycle

    monkeypatch.setattr(collect, "collect_once", fake_collect)
    monkeypatch.setattr(collect.time, "sleep", lambda _: None)
    with pytest.raises(StopIteration):
        collect.run(FakeClient({}), db)
    lines = [line.split(" ", 1)[1] for line in capsys.readouterr().out.splitlines()]
    assert lines == [
        "new rows: none",
        "new rows: {'battery': 1}",
        "error: ReadTimeout GET /token",
        "new rows: none",  # recovered
        *["new rows: none"] * 2,  # every domain failed, twice
        "new rows: none",  # recovered
    ]
