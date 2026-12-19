import httpx
import pytest

from polestar import collect
from polestar.client import DOMAINS
from polestar.collect import connect, store

VIN = "TESTVIN0123456789"


@pytest.fixture
def db(tmp_path):
    return connect(str(tmp_path / "t.db"))


def count(db, domain=None):
    q, a = ("SELECT COUNT(*) FROM snapshots WHERE domain = ?", (domain,)) if domain else ("SELECT COUNT(*) FROM snapshots", ())
    return db.execute(q, a).fetchone()[0]


class FakeClient:
    """Scripted telemetry: `behaviour[domain]` is a payload dict or an exception to raise."""
    def __init__(self, behaviour, vins=(VIN,)):
        self.behaviour, self.vins, self.polled = behaviour, list(vins), []

    def vehicles(self):
        return {"data": self.vins}

    def telemetry(self, vin, domain):
        self.polled.append((vin, domain))
        b = self.behaviour.get(domain, {"timestamp": {"seconds": 1000}, "metaEventId": f"{vin}-{domain}-1"})
        if isinstance(b, Exception):
            raise b
        return {"data": b}


def status_error(code):
    return httpx.HTTPStatusError("x", request=httpx.Request("GET", "http://t"), response=httpx.Response(code))


def test_store_dedupes_on_meta_event_id(db):
    p = {"timestamp": {"seconds": 1000}, "metaEventId": "e1", "batteryChargeLevelPercentage": 50}
    assert store(db, VIN, "battery", p) is True
    assert store(db, VIN, "battery", dict(p)) is False
    assert count(db) == 1


def test_store_without_event_id_dedupes_on_content_not_on_time(db, monkeypatch):
    p = {"batteryChargeLevelPercentage": 50}              # no id, no timestamp
    monkeypatch.setattr(collect.time, "time", lambda: 1.0)
    assert store(db, VIN, "battery", p) is True
    monkeypatch.setattr(collect.time, "time", lambda: 2.0)   # a later poll of the same payload
    assert store(db, VIN, "battery", dict(p)) is False
    assert store(db, VIN, "battery", {"batteryChargeLevelPercentage": 51}) is True


def test_collect_once_stores_every_domain_and_commits(db, tmp_path):
    new = collect.collect_once(FakeClient({}), db)
    assert new == {d: 1 for d in DOMAINS}
    assert count(connect(str(tmp_path / "t.db"))) == len(DOMAINS)    # visible from another connection: committed
    assert collect.collect_once(FakeClient({}), db) == {d: 0 for d in DOMAINS}   # same events: nothing new


def test_404_is_skipped_silently_and_other_errors_are_logged(db, capsys):
    new = collect.collect_once(FakeClient({"chargeLocations": status_error(404), "health": status_error(500)}), db)
    assert "chargeLocations" not in new and "health" not in new
    out = capsys.readouterr().out
    assert "health: HTTP 500" in out and "chargeLocations" not in out


def test_timeout_on_one_domain_does_not_lose_the_others(db):
    new = collect.collect_once(FakeClient({"location": httpx.ReadTimeout("slow")}), db)
    assert "location" not in new and new["battery"] == 1


def test_rows_fetched_before_an_unexpected_error_are_still_committed(db, tmp_path):
    with pytest.raises(KeyError):
        collect.collect_once(FakeClient({"exterior": {"metaEventId": "x"}, "health": KeyError("boom")}), db)
    assert count(connect(str(tmp_path / "t.db")), "battery") == 1


def put(db, domain, ts, **p):
    store(db, VIN, domain, {"timestamp": {"seconds": ts}, "metaEventId": f"{domain}{ts}", **p})


def test_is_active_when_driving_or_dc_charging(db):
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


def test_a_poll_that_fetches_data_records_the_time_even_when_nothing_is_new(db, monkeypatch):
    from polestar import freshness
    assert freshness.age_seconds(db) is None                       # before the first poll
    monkeypatch.setattr(collect.time, "time", lambda: 5000.0)
    collect.collect_once(FakeClient({}), db)
    assert freshness.age_seconds(db, now=5600) == 600
    collect.collect_once(FakeClient({}), db)                       # same events again: nothing new, still a live poll
    assert db.execute("SELECT COUNT(*) FROM poll_status").fetchone()[0] == 1


def test_a_poll_where_everything_fails_does_not_count_as_fresh(db):
    from polestar import freshness
    collect.collect_once(FakeClient({d: status_error(500) for d in DOMAINS}), db)
    assert freshness.age_seconds(db) is None
    collect.collect_once(FakeClient({d: status_error(404) for d in DOMAINS}), db)
    assert freshness.age_seconds(db) is None


def test_collect_once_filters_vin_when_configured(db, tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.toml"))
    vin2 = "TESTVIN9876543210"

    monkeypatch.setenv("POLESTAR_VIN", vin2)
    c1 = FakeClient({}, vins=[VIN, vin2])
    collect.collect_once(c1, db)
    assert {v for v, _ in c1.polled} == {vin2}
    assert db.execute("SELECT DISTINCT vin FROM snapshots").fetchall() == [(vin2,)]

    monkeypatch.delenv("POLESTAR_VIN")
    c2 = FakeClient({}, vins=[VIN, vin2])
    collect.collect_once(c2, db)
    assert {v for v, _ in c2.polled} == {VIN, vin2}
    assert {r[0] for r in db.execute("SELECT DISTINCT vin FROM snapshots")} == {VIN, vin2}


def test_is_active_isolates_vins(db, tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.toml"))
    monkeypatch.delenv("POLESTAR_VIN", raising=False)
    vin2 = "TESTVIN9876543210"
    store(db, VIN, "battery", {"timestamp": {"seconds": 10}, "metaEventId": "b1", "chargingStatusV2": "CHARGING_STATUS_V2_IDLE"})
    store(db, vin2, "availability", {"timestamp": {"seconds": 20}, "metaEventId": "a2", "usageMode": "USAGE_MODE_DRIVING"})
    db.commit()
    assert not collect.is_active(db)
    assert collect.is_active(db, vin=vin2)
    monkeypatch.setenv("POLESTAR_VIN", vin2)
    assert collect.is_active(db)


def test_format_error_oauth2_json():
    req = httpx.Request("POST", "https://pc-api.polestar.com/eu-north-1/data-portal/m2m/token")
    res = httpx.Response(401, json={"error": "invalid_client", "error_description": "Invalid client credentials"}, request=req)
    exc = httpx.HTTPStatusError("401", request=req, response=res)
    assert collect._format_error(exc) == (
        "HTTP 401 POST /eu-north-1/data-portal/m2m/token (invalid_client: Invalid client credentials)"
    )


def test_format_error_m2m_json():
    req = httpx.Request("GET", "https://pc-api.polestar.com/eu-north-1/data-portal/m2m/v1/vehicles")
    res = httpx.Response(403, json={"error": {"code": "AUTHZ_NO_BINDING", "message": "No VIN authorization binding"}}, request=req)
    exc = httpx.HTTPStatusError("403", request=req, response=res)
    assert collect._format_error(exc) == (
        "HTTP 403 GET /eu-north-1/data-portal/m2m/v1/vehicles (AUTHZ_NO_BINDING: No VIN authorization binding)"
    )


def test_format_error_redacts_vin_and_omits_non_json_body():
    req = httpx.Request("GET", f"https://pc-api.polestar.com/eu-north-1/data-portal/m2m/v1/vehicles/{VIN}/telemetry/battery")
    res = httpx.Response(502, text="<html><body>Bad Gateway</body></html>", request=req)
    exc = httpx.HTTPStatusError("502", request=req, response=res)
    formatted = collect._format_error(exc)
    assert formatted == "HTTP 502 GET /eu-north-1/data-portal/m2m/v1/vehicles/<vin>/telemetry/battery"
    assert VIN not in formatted
    assert "<html>" not in formatted


def test_format_error_non_status_httpx_and_value_error():
    timeout = httpx.ReadTimeout("timed out", request=httpx.Request("POST", "https://api.example/m2m/token"))
    assert collect._format_error(timeout) == "ReadTimeout POST /m2m/token"
    assert collect._format_error(ValueError("bad bool")) == "ValueError: bad bool"


def test_collect_once_logs_domain_error_detail_and_redacts_vin(db, capsys):
    req = httpx.Request("GET", f"https://pc-api.polestar.com/eu-north-1/data-portal/m2m/v1/vehicles/{VIN}/telemetry/health")
    res = httpx.Response(403, json={"error": {"code": "AUTHZ_VIN_UNAUTHORIZED", "message": f"VIN {VIN} rejected"}}, request=req)
    exc = httpx.HTTPStatusError("403", request=req, response=res)
    collect.collect_once(FakeClient({"health": exc}), db)
    out = capsys.readouterr().out
    assert "health: HTTP 403 (AUTHZ_VIN_UNAUTHORIZED: VIN <vin> rejected)" in out
    assert VIN not in out


def test_main_logs_detailed_http_status_error(db, tmp_path, monkeypatch, capsys):
    import sys

    req = httpx.Request("POST", "https://pc-api.polestar.com/eu-north-1/data-portal/m2m/token")
    res = httpx.Response(401, json={"error": "invalid_client", "error_description": "Invalid client credentials"}, request=req)
    exc = httpx.HTTPStatusError("401", request=req, response=res)

    class FailingClient:
        def vehicles(self):
            raise exc

    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.toml"))
    monkeypatch.setattr(sys, "argv", ["collect", "--once"])
    monkeypatch.setattr(collect, "PolestarClient", FailingClient)
    monkeypatch.setattr(collect, "connect", lambda: db)
    collect.main()
    out = capsys.readouterr().out
    assert "error: HTTP 401 POST /eu-north-1/data-portal/m2m/token (invalid_client: Invalid client credentials)" in out
