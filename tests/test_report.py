import datetime as dt
import json
from zoneinfo import ZoneInfo

import httpx
import pytest

from polestar import costs, report, stats
from polestar.collect import connect, store

VIN = "TESTVIN0123456789"
TZ = ZoneInfo("Europe/Paris")
KEY_VARS = (
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "MISTRAL_API_KEY", "XAI_API_KEY",
    "REPORT_ENABLED", "REPORT_PROVIDER", "REPORT_MODEL", "REPORT_BASE_URL", "REPORT_SCHEDULE",
)


@pytest.fixture(autouse=True)
def no_personal_config(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.toml"))   # defaults only, never the real config.toml
    monkeypatch.setattr(report, "load_dotenv", lambda: None)
    for var in KEY_VARS:
        monkeypatch.delenv(var, raising=False)


def _mock_http(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def epoch(day, hour, minute=0):
    return (dt.datetime(2026, 5, day, hour, tzinfo=TZ) + dt.timedelta(minutes=minute)).timestamp()


def snap(db, n, domain, t, **p):
    store(db, VIN, domain, {"vin": VIN, "timestamp": {"seconds": str(int(t))}, "metaEventId": f"e{n}", **p})


@pytest.fixture
def db(tmp_path):
    d = connect(str(tmp_path / "t.db"))
    n = 0
    # 2026-W20 = Mon 11 May .. Sun 17 May. One 30 km trip (6 % SoC) on Tue 12 May, one charge on Wed 13 May.
    for k in range(7):
        n += 1; snap(d, n, "odometer", epoch(12, 7, 5 * k), odometerMeters=5_000_000 + 5_000 * k)
    n += 1; snap(d, n, "availability", epoch(12, 7), usageMode="USAGE_MODE_DRIVING")
    n += 1; snap(d, n, "availability", epoch(12, 7, 30), usageMode="USAGE_MODE_INACTIVE")
    n += 1; snap(d, n, "battery", epoch(12, 7), batteryChargeLevelPercentage=70, chargingStatusV2="CHARGING_STATUS_V2_IDLE")
    n += 1; snap(d, n, "battery", epoch(12, 8), batteryChargeLevelPercentage=64, chargingStatusV2="CHARGING_STATUS_V2_IDLE")
    for k in range(5):
        n += 1; snap(d, n, "battery", epoch(13, 23, 15 * k), batteryChargeLevelPercentage=64 + 4 * k,
                     chargingStatusV2="CHARGING_STATUS_V2_CHARGING", chargingPowerWatts=7000, chargingType="CHARGING_TYPE_AC")
    n += 1; snap(d, n, "location", epoch(12, 6), coordinate={"latitude": 50.1234, "longitude": 3.5678})
    d.commit()
    return d


def test_week_helpers():
    assert stats.week_start("2026-W20") == dt.date(2026, 5, 11)
    assert stats.week_id(dt.date(2026, 5, 17)) == "2026-W20"
    # Wednesday 20 May 2026: the last full week is 11-17 May
    assert stats.last_full_week(dt.datetime(2026, 5, 20, 12)) == "2026-W20"
    # Sunday evening 17 May: that week has not ended yet, so the previous one
    assert stats.last_full_week(dt.datetime(2026, 5, 17, 23)) == "2026-W19"


def test_period_ids_for_every_kind():
    assert stats.kind_of("2026-W05") == "week" and stats.kind_of("2026-11") == "month"
    assert stats.kind_of("2026-Q4") == "quarter" and stats.kind_of("2026") == "year"
    assert stats.bounds("2026-12") == ("month", dt.date(2026, 12, 1), dt.date(2027, 1, 1))
    assert stats.bounds("2026-Q4") == ("quarter", dt.date(2026, 10, 1), dt.date(2027, 1, 1))
    assert stats.bounds("2026") == ("year", dt.date(2026, 1, 1), dt.date(2027, 1, 1))
    assert stats.previous("2026-01") == "2025-12" and stats.previous("2026-Q1") == "2025-Q4" and stats.previous("2026") == "2025"
    now = dt.datetime(2026, 11, 25, 9)
    assert [stats.last_full(k, now) for k in stats.KINDS] == ["2026-W47", "2026-10", "2026-Q3", "2025"]
    # on the first day of a quarter the one that just ended is due
    assert stats.last_full("quarter", dt.datetime(2026, 10, 1, 8)) == "2026-Q3"
    assert stats.label("2026-11") == "November 2026" and stats.label("2026-Q4") == "Q4 2026"
    assert stats.label("2026-W47") == "Week 47 · 16–22 Nov 2026"
    for bad in ("2026-99", "2026-00", "2026-W54", "2026-W00", "bogus"):
        with pytest.raises(ValueError):
            stats.kind_of(bad)
        with pytest.raises(ValueError):
            stats.bounds(bad)


def test_month_and_quarter_stats(db):
    m = stats.summary(db, "2026-05")
    assert m["kind"] == "month" and m["period"] == {"start": "2026-05-01", "end": "2026-05-31"}
    assert m["driving"]["trips"] == 1 and "by_month" not in m
    q = stats.summary(db, "2026-Q2")
    assert q["by_month"][0]["month"] == "2026-05" and q["by_month"][0]["km"] == 30.0
    blob = json.dumps([m, q])
    assert VIN not in blob and "latitude" not in blob and "3.5678" not in blob and "50.1234" not in blob
    assert "monthly" in report.build_prompt(m) and "by_month" in report.build_prompt(q)


def test_reports_are_listed_by_kind_and_due_skips_stored_ones(db):
    for pid in ("2026-W20", "2026-W19", "2026-05", "2026-Q2"):
        report.store(db, pid, "## x", {}, "anthropic/claude-sonnet-5-5")
    assert [r["week"] for r in report.list_reports(db, "week")] == ["2026-W20", "2026-W19"]
    assert [r["week"] for r in report.list_reports(db, "month")] == ["2026-05"]
    report.record_failure(db, "2026-06", "failed while generating the report")
    assert report.latest_failure(db, "week") is None and report.latest_failure(db, "month")["week"] == "2026-06"
    assert report.due(db, dt.datetime(2026, 7, 2, 9)) == []   # Q2 is stored; W26, June and 2025 have no data


def test_weekly_stats_contents_and_privacy(db):
    s = stats.summary(db, "2026-W20")
    assert s["period"] == {"start": "2026-05-11", "end": "2026-05-17"}
    assert s["driving"]["trips"] == 1 and s["driving"]["km"] == 30.0
    assert s["charging"]["sessions"] == 1 and s["charging"]["peak_kw"] == 7.0
    assert s["previous_period_driving"]["trips"] == 0
    blob = json.dumps(s)
    assert VIN not in blob and "latitude" not in blob and "3.5678" not in blob and "50.1234" not in blob


def test_weekly_stats_use_a_manual_cost(db):
    assert stats.summary(db, "2026-W20")["charging"]["cost_eur"] is None          # no price configured: unknown
    costs.set_cost(db, int(epoch(13, 23)), 6.4)
    s = stats.summary(db, "2026-W20")["charging"]
    assert s["cost_eur"] == 6.4 and s["potential_saving_eur"] == 0


def test_failure_is_recorded_shown_until_a_report_exists_and_then_cleared(db):
    assert report.latest_failure(db) is None
    report.record_failure(db, "2026-W21", "failed while generating the report (exit 1)")
    report.record_failure(db, "2026-W21", "failed while storing the report (exit 1)")     # a later run replaces it
    got = report.latest_failure(db)
    assert got["week"] == "2026-W21" and "storing" in got["error"] and got["failed_at"].endswith("+00:00")
    report.store(db, "2026-W21", "## ok", {"week": "2026-W21"}, "anthropic/claude-sonnet-5-5")
    assert report.latest_failure(db) is None
    assert db.execute("SELECT COUNT(*) FROM report_failures").fetchone()[0] == 0


def test_failure_text_is_truncated(db):
    report.record_failure(db, "2026-W21", "x" * 1000)
    assert len(report.latest_failure(db)["error"]) == 300


def test_record_failure_rejects_invalid_period_ids(db):
    for bad in ("*", "bad", "", "2026-99"):
        with pytest.raises(ValueError):
            report.record_failure(db, bad, "some error")
    assert db.execute("SELECT COUNT(*) FROM report_failures").fetchone()[0] == 0


def test_cli_failed_reads_the_reason_from_stdin(db, tmp_path, monkeypatch):
    import io
    import sys
    monkeypatch.setattr(report, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(sys, "argv", ["report", "--failed", "2026-W22"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("failed while generating the report (exit 1)"))
    report.main()
    assert report.latest_failure(db)["week"] == "2026-W22"


def test_report_store_roundtrip(db):
    assert not report.exists(db, "2026-W20")
    report.store(db, "2026-W20", "## Hi\n- a\n", {"week": "2026-W20"}, "anthropic/claude-sonnet-5-5")
    assert report.exists(db, "2026-W20")
    assert report.list_weeks(db)[0]["week"] == "2026-W20"
    got = report.get(db, "2026-W20")
    assert got["markdown"].startswith("## Hi") and got["model"] == "anthropic/claude-sonnet-5-5"


@pytest.mark.parametrize(
    "provider,env_var,expected_url,auth_header,expected_auth,resp_json,expected_model",
    [
        (
            "anthropic",
            "ANTHROPIC_API_KEY",
            "https://api.anthropic.com/v1/messages",
            "x-api-key",
            "sk-ant-test",
            {"content": [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "## Fake week\n- ok"}]},
            "claude-sonnet-5-5",
        ),
        (
            "openai",
            "OPENAI_API_KEY",
            "https://api.openai.com/v1/chat/completions",
            "authorization",
            "Bearer sk-oai-test",
            {"choices": [{"message": {"content": "## Fake week\n- ok"}}]},
            "gpt-6.2-sol",
        ),
        (
            "gemini",
            "GEMINI_API_KEY",
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent",
            "x-goog-api-key",
            "gem-test",
            {"candidates": [{"content": {"parts": [{"thought": True, "text": "internal"}, {"text": "## Fake week\n- ok"}]}}]},
            "gemini-4-hydrogen",
        ),
        (
            "mistral",
            "MISTRAL_API_KEY",
            "https://api.mistral.ai/v1/chat/completions",
            "authorization",
            "Bearer mis-test",
            {"choices": [{"message": {"content": [{"type": "text", "text": "## Fake week\n- ok"}]}}]},
            "mistral-large-latest",
        ),
        (
            "xai",
            "XAI_API_KEY",
            "https://api.x.ai/v1/chat/completions",
            "authorization",
            "Bearer xai-test",
            {"choices": [{"message": {"content": "## Fake week\n- ok"}}]},
            "grok-4.7",
        ),
    ],
)
def test_generate_each_provider(db, monkeypatch, provider, env_var, expected_url, auth_header, expected_auth, resp_json, expected_model):
    monkeypatch.setenv(env_var, expected_auth.removeprefix("Bearer "))
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json=resp_json)

    http = _mock_http(handler)
    md = report.generate(db, "2026-W20", http=http)
    assert md == "## Fake week\n- ok"
    assert len(calls) == 1
    req = calls[0]
    assert str(req.url) == expected_url
    assert req.url.query == b""
    assert req.headers[auth_header] == expected_auth
    body = json.loads(req.content)
    prompt_text = (
        body["messages"][0]["content"]
        if provider != "gemini"
        else body["contents"][0]["parts"][0]["text"]
    )
    assert '"period_id": "2026-W20"' in prompt_text
    assert VIN not in prompt_text and "50.1234" not in prompt_text and "3.5678" not in prompt_text
    if provider == "anthropic":
        assert req.headers["anthropic-version"] == report.ANTHROPIC_VERSION
        assert body["model"] == expected_model and body["max_tokens"] == 2048
    elif provider == "gemini":
        assert "max_tokens" not in body
    else:
        assert body["model"] == expected_model and "max_tokens" not in body
    assert report.get(db, "2026-W20")["model"] == f"{provider}/{expected_model}"

    # second call without force reuses the stored report without calling HTTP
    md2 = report.generate(db, "2026-W20", http=http)
    assert md2 == md and len(calls) == 1
    # force=True regenerates
    report.generate(db, "2026-W20", force=True, http=http)
    assert len(calls) == 2


def test_gemini_accepts_google_api_key(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "goog-test")
    prov, mod, key, url = report.resolve_provider()
    assert (prov, mod, key, url) == ("gemini", "gemini-4-hydrogen", "goog-test", None)


def test_custom_base_url_override(db, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proxy")
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": "## Proxy report"}}]})

    md = report.generate(db, "2026-W20", model="my-model", base_url="https://proxy.example/v1/", http=_mock_http(handler))
    assert md == "## Proxy report"
    assert str(calls[0].url) == "https://proxy.example/v1/chat/completions"
    assert json.loads(calls[0].content)["model"] == "my-model"
    assert report.get(db, "2026-W20")["model"] == "openai/my-model"


def test_resolve_provider_errors_and_explicit_selection(monkeypatch):
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        report.resolve_provider()

    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-1")
    monkeypatch.setenv("OPENAI_API_KEY", "oai-1")
    with pytest.raises(RuntimeError, match="multiple report API keys"):
        report.resolve_provider()

    assert report.resolve_provider(provider="openai")[:3] == ("openai", "gpt-6.2-sol", "oai-1")

    with pytest.raises(RuntimeError, match="unknown report provider"):
        report.resolve_provider(provider="nonexistent")

    with pytest.raises(RuntimeError, match="MISTRAL_API_KEY is not set"):
        report.resolve_provider(provider="mistral")


def test_retries_on_429_and_503(monkeypatch):
    sleeps = []
    monkeypatch.setattr(report.time, "sleep", sleeps.append)
    responses = iter([
        httpx.Response(429, headers={"Retry-After": "999"}, json={"error": {"message": "slow down"}}),
        httpx.Response(503, json={"error": {"message": "unavailable"}}),
        httpx.Response(200, json={"choices": [{"message": {"content": "## After retry"}}]}),
    ])
    http = _mock_http(lambda req: next(responses))
    out = report.call_llm("hi", "openai", "gpt-6.2-sol", "secret-key", http=http)
    assert out == "## After retry"
    assert sleeps == [60, 2]


def test_http_error_and_empty_response_raise_without_leaking_key(db, monkeypatch):
    secret = "sk-super-secret-value"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    bad = _mock_http(lambda req: httpx.Response(401, json={"error": {"message": f"bad key {secret}".replace(secret, "invalid")}}))
    with pytest.raises(RuntimeError, match="HTTP 401") as exc_info:
        report.generate(db, "2026-W20", http=bad)
    assert secret not in str(exc_info.value)
    assert not report.exists(db, "2026-W20")

    empty = _mock_http(lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]}))
    with pytest.raises(RuntimeError, match="empty response") as exc_info2:
        report.generate(db, "2026-W20", http=empty)
    assert secret not in str(exc_info2.value)
    assert not report.exists(db, "2026-W20")


def test_grade_calls_provider_and_stores_score(db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")
    report.store(db, "2026-W20", "## Good week\n- 30 km driven", {"driving": {"trips": 1}}, "anthropic/claude-sonnet-5-5")
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={"content": [{"type": "text", "text": '{"score": 8, "reason": "Sharp and accurate."}'}]})

    score, reason = report.grade(db, "2026-W20", http=_mock_http(handler))
    assert (score, reason) == (8, "Sharp and accurate.")
    assert "## Good week" in json.loads(calls[0].content)["messages"][0]["content"]
    got = report.get(db, "2026-W20")
    assert got["score"] == 8 and got["score_note"] == "Sharp and accurate."


def test_cli_check(monkeypatch, capsys):
    import sys
    monkeypatch.setattr(sys, "argv", ["report", "--check"])
    with pytest.raises(SystemExit) as exc_info:
        report.main()
    assert "no report API key found" in str(exc_info.value)

    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    report.main()
    assert capsys.readouterr().out.strip() == "gemini/gemini-4-hydrogen"


def test_parse_grade_reads_clamps_and_rejects():
    assert report.parse_grade('{"score": 8, "reason": "Spots the  peak-rate habit."}') == (8, "Spots the peak-rate habit.")
    assert report.parse_grade('Sure:\n{"score": 14, "reason": "x"}\nthanks')[0] == 10      # JSON inside prose, clamped
    assert report.parse_grade('{"score": 0.4, "reason": "x"}')[0] == 1
    for bad in ("", "no json here", '{"reason": "missing score"}', '{"score": "high"}'):
        with pytest.raises((ValueError, KeyError)):
            report.parse_grade(bad)
    assert report.parse_grade('Sure:\n{"score": 7, "reason": "Nice } brace and { ok."}\nthanks') == (
        7, "Nice } brace and { ok."
    )


def test_list_reports_ignores_invalid_period_ids(db):
    for pid in ("2026-W20", "2026-99", "2026-W54"):
        report.store(db, pid, "## x", {}, "sonnet")
    assert [r["week"] for r in report.list_reports(db, None)] == ["2026-W20"]


def test_due_skips_periods_without_data(db):
    # W20 has the fixture's trip and charge; W21, June, Q2... the quarter and year have data too, 2025 does not
    now = dt.datetime(2026, 7, 2, 9)
    assert report.due(db, now) == ["2026-Q2"]                  # W26, June and 2025 hold no trips and no sessions
    assert report.has_data({"driving": {"trips": 0}, "charging": {"sessions": 1}})
    assert not report.has_data({"driving": {"trips": 0}, "charging": {"sessions": 0}})


def test_due_catches_up_missed_weeks_and_retries_failed_periods(db):
    # Add trips in W21 (Tue 19 May) and W22 (Tue 26 May), plus a prior report in W19
    n = 100
    for day in (19, 26):
        n += 1; snap(db, n, "odometer", epoch(day, 7), odometerMeters=5_100_000 + day * 1000)
        n += 1; snap(db, n, "odometer", epoch(day, 7, 20), odometerMeters=5_110_000 + day * 1000)
        n += 1; snap(db, n, "availability", epoch(day, 7), usageMode="USAGE_MODE_DRIVING")
        n += 1; snap(db, n, "availability", epoch(day, 7, 20), usageMode="USAGE_MODE_INACTIVE")
    db.commit()
    report.store(db, "2026-W19", "## w19", {}, "sonnet")
    now = dt.datetime(2026, 6, 3, 9)                          # Wednesday of W23 -> last full week is W22
    assert report.due(db, now) == ["2026-W20", "2026-W21", "2026-W22", "2026-05"]

    # After W22 is stored, an older failed ended period (W20) is retried; unended (W23) or invalid IDs are skipped
    report.store(db, "2026-W22", "## w22", {}, "sonnet")
    report.store(db, "2026-05", "## may", {}, "sonnet")
    report.record_failure(db, "2026-W20", "timeout")
    report.record_failure(db, "2026-W23", "not ended yet")
    # Seed a legacy row that predates strict period validation.
    db.execute("INSERT INTO report_failures (week, failed_at, error) "
               "VALUES ('2026-99', '2026-06-03T09:00:00+00:00', 'bogus')")
    db.commit()
    assert report.due(db, now) == ["2026-W20"]


def test_stats_main_initializes_empty_db(tmp_path, monkeypatch, capsys):
    import sys
    p = str(tmp_path / "new" / "stats.db")
    monkeypatch.setattr(stats, "DB_PATH", p)
    monkeypatch.setattr(sys, "argv", ["stats", "--period", "2026-W20"])
    stats.main()
    out = json.loads(capsys.readouterr().out)
    assert out["period_id"] == "2026-W20" and out["driving"]["trips"] == 0


def test_best_picks_the_highest_grade_with_data(db):
    full = {"driving": {"trips": 3}, "charging": {"sessions": 1}}
    empty = {"driving": {"trips": 0}, "charging": {"sessions": 0}}
    for pid, st_ in (("2026-W18", full), ("2026-W19", full), ("2026-W20", full), ("2026-W21", empty)):
        report.store(db, pid, "## x", st_, "anthropic/claude-sonnet-5-5")
    assert report.best(db, "week") == {"week": "2026-W21", "score": None, "score_note": None}   # nothing graded: latest
    report.store_grade(db, "2026-W18", 8, "Good")
    report.store_grade(db, "2026-W19", 6, "Fine")
    report.store_grade(db, "2026-W21", 10, "Empty but loud")                                   # fails the data gate
    assert report.best(db, "week")["week"] == "2026-W18"
    report.store_grade(db, "2026-W20", 8, "Also good")                                         # a tie goes to the newest
    assert report.best(db, "week") == {"week": "2026-W20", "score": 8, "score_note": "Also good"}
    assert report.best(db, "month") is None
    assert report.ungraded(db) == []


def test_old_databases_get_the_grade_columns(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE reports (week TEXT PRIMARY KEY, created_at TEXT NOT NULL, model TEXT, "
                "markdown TEXT NOT NULL, stats TEXT NOT NULL)")
    old.execute("INSERT INTO reports VALUES ('2026-W20', 'x', 'sonnet', '## old', '{}')")
    old.commit(); old.close()
    d = connect(path)
    assert {"score", "score_note"} <= {r[1] for r in d.execute("PRAGMA table_info(reports)")}
    assert report.ungraded(d) == ["2026-W20"]
    connect(path)                                                 # a second connect does not try to add them again


def test_trip_crossing_period_cutoff_does_not_inflate_parked_drain(tmp_path):
    d = connect(str(tmp_path / "cross.db"))
    n = 0
    # Trip starts Sun 17 May 23:45 (2026-W20) and ends Mon 18 May 00:20 (2026-W21).
    for ts_ep, mode, odo_m in ((epoch(17, 23, 45), "USAGE_MODE_DRIVING", 5_000_000),
                               (epoch(18, 0, 20), "USAGE_MODE_INACTIVE", 5_020_000)):
        n += 1; snap(d, n, "availability", ts_ep, usageMode=mode)
        n += 1; snap(d, n, "odometer", ts_ep, odometerMeters=odo_m)
    for ts_ep, soc in ((epoch(18, 0, 5), 64), (epoch(18, 0, 25), 58), (epoch(18, 2, 0), 57)):
        n += 1; snap(d, n, "battery", ts_ep, batteryChargeLevelPercentage=soc,
                     chargingStatusV2="CHARGING_STATUS_V2_IDLE")
    d.commit()

    s = stats.summary(d, "2026-W21")
    assert s["driving"]["trips"] == 0
    assert s["battery"]["parked_drain_pct"] == 1.0


def test_periods_with_data_returns_newest_first():
    import pandas as pd
    trips = pd.DataFrame({"start": pd.to_datetime(["2026-05-12T07:00Z", "2026-05-19T07:00Z"])})
    sessions = pd.DataFrame({"start": pd.to_datetime(["2026-05-13T21:00Z", "2026-06-02T10:00Z"])})
    assert stats.periods_with_data(trips, sessions, "month", TZ) == ["2026-06", "2026-05"]
    assert stats.periods_with_data(trips, sessions, "week", TZ) == ["2026-W23", "2026-W21", "2026-W20"]
    assert stats.periods_with_data(pd.DataFrame(), pd.DataFrame(), "month", TZ) == []
    with pytest.raises(ValueError, match="unknown period kind"):
        stats.periods_with_data(trips, sessions, "decade", TZ)


def test_provider_status(monkeypatch):
    label, err = report.provider_status()
    assert label is None and "ANTHROPIC_API_KEY" in err
    secret = "sk-ant-never-leak"
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    label, err = report.provider_status()
    assert label == "anthropic/claude-sonnet-5-5" and err is None
    assert secret not in label


def test_run_period_generates_and_grades_and_clears_failure(db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")
    report.record_failure(db, "2026-W20", "old error")
    replies = iter([
        {"content": [{"type": "text", "text": "## Great week\n- 30 km driven"}]},
        {"content": [{"type": "text", "text": '{"score": 9, "reason": "Clear and accurate."}'}]},
    ])
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json=next(replies))

    res = report.run_period(db, "2026-W20", http=_mock_http(handler))
    assert res == {"period": "2026-W20", "status": "generated", "grade": (9, "Clear and accurate."),
                   "error": None, "grade_error": None, "preserved": False}
    assert len(calls) == 2
    assert report.latest_failure(db) is None
    got = report.get(db, "2026-W20")
    assert got["markdown"].startswith("## Great week") and got["score"] == 9

    # Calling again without force skips with zero HTTP calls
    res_skip = report.run_period(db, "2026-W20", force=False, http=_mock_http(handler))
    assert res_skip["status"] == "skipped" and res_skip["preserved"] is True and len(calls) == 2


def test_run_period_data_gate_skips_empty_period(db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")
    calls = []
    http = _mock_http(lambda req: (calls.append(req), httpx.Response(200, json={}))[1])
    res = report.run_period(db, "2026-W25", http=http)
    assert res["status"] == "no_data" and "No trips or charge sessions" in res["error"]
    assert calls == [] and report.latest_failure(db) is None and not report.exists(db, "2026-W25")


def test_run_period_failures_preserve_existing_and_record_new(db, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")
    bad = _mock_http(lambda req: httpx.Response(500, json={"error": {"message": "boom"}}))
    monkeypatch.setattr(report.time, "sleep", lambda _: None)

    res = report.run_period(db, "2026-W20", http=bad)
    assert res["status"] == "failed" and res["preserved"] is False and "HTTP 500" in res["error"]
    assert not report.exists(db, "2026-W20")
    assert report.latest_failure(db)["week"] == "2026-W20"

    report.store(db, "2026-W20", "## Original", {"driving": {"trips": 1}}, "openai/gpt-6.2-sol")
    report.store_grade(db, "2026-W20", 8, "Solid.")
    res_regen = report.run_period(db, "2026-W20", force=True, http=bad)
    assert res_regen["status"] == "failed" and res_regen["preserved"] is True
    kept = report.get(db, "2026-W20")
    assert kept["markdown"] == "## Original" and kept["score"] == 8


def test_run_period_keeps_report_when_grading_fails(db, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")
    replies = iter([
        httpx.Response(200, json={"choices": [{"message": {"content": "## Kept report"}}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]}),
    ])
    res = report.run_period(db, "2026-W20", http=_mock_http(lambda req: next(replies)))
    assert res["status"] == "generated" and res["grade"] is None and res["grade_error"]
    assert report.get(db, "2026-W20")["markdown"] == "## Kept report"
    assert report.latest_failure(db) is None


def test_run_due_runs_due_grades_ungraded_and_continues_on_failure(db, monkeypatch):
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        report.run_due(db, now=dt.datetime(2026, 7, 2, 9))
    assert report.latest_failure(db) is None

    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")
    monkeypatch.setattr(report.time, "sleep", lambda _: None)
    # Add data in W21 so two periods are due (W20 and W21); add an older stored ungraded report (W19).
    n = 200
    n += 1; snap(db, n, "odometer", epoch(19, 7), odometerMeters=5_100_000)
    n += 1; snap(db, n, "odometer", epoch(19, 7, 20), odometerMeters=5_110_000)
    n += 1; snap(db, n, "availability", epoch(19, 7), usageMode="USAGE_MODE_DRIVING")
    n += 1; snap(db, n, "availability", epoch(19, 7, 20), usageMode="USAGE_MODE_INACTIVE")
    db.commit()
    report.store(db, "2026-W19", "## W19", {"driving": {"trips": 1}}, "openai/gpt-6.2-sol")

    def handler(req):
        body = json.loads(req.content)
        prompt = body["messages"][0]["content"]
        if "You grade" in prompt:
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"score": 7, "reason": "Ok."}'}}]})
        if '"period_id": "2026-W20"' in prompt:
            return httpx.Response(400, json={"error": {"message": "bad req"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "## Generated W21"}}]})

    out = report.run_due(db, now=dt.datetime(2026, 5, 27, 9), http=_mock_http(handler))
    by_id = {r["period"]: r["status"] for r in out["results"]}
    assert by_id == {"2026-W20": "failed", "2026-W21": "generated"}
    assert out["graded"] == ["2026-W19"] and out["grade_errors"] == []
    assert report.get(db, "2026-W19")["score"] == 7
    assert report.get(db, "2026-W21")["score"] == 7
    assert report.latest_failure(db)["week"] == "2026-W20"


def test_schedule_state_helpers_preserve_last_run_and_overrides(db):
    from polestar import config
    cfg = config.load()
    assert report.effective_schedule(db, cfg) == {
        "enabled": True, "time": "08:15", "override": False, "last_run_date": None,
    }
    report.record_schedule_run(db, dt.date(2026, 5, 20))
    report.set_schedule(db, False, "09:30")
    assert report.effective_schedule(db, cfg) == {
        "enabled": False, "time": "09:30", "override": True, "last_run_date": "2026-05-20",
    }
    report.record_schedule_run(db, dt.date(2026, 5, 21))
    assert report.effective_schedule(db, cfg) == {
        "enabled": False, "time": "09:30", "override": True, "last_run_date": "2026-05-21",
    }
    report.clear_schedule(db)
    assert report.effective_schedule(db, cfg) == {
        "enabled": True, "time": "08:15", "override": False, "last_run_date": "2026-05-21",
    }
    with pytest.raises(ValueError, match="invalid report schedule"):
        report.set_schedule(db, True, "off")


def test_maybe_run_scheduled_gates_runs_once_daily_and_notifies(db, monkeypatch):
    from polestar import config
    notes = []

    def notify(title, msg):
        notes.append((title, msg))

    # Disabled via [report] enabled = false
    monkeypatch.setenv("REPORT_ENABLED", "false")
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")
    assert report.maybe_run_scheduled(db, config.load(), now=dt.datetime(2026, 5, 20, 9, 0, tzinfo=TZ), notify=notify) is None
    monkeypatch.delenv("REPORT_ENABLED")

    # Disabled via schedule = off
    monkeypatch.setenv("REPORT_SCHEDULE", "off")
    assert report.maybe_run_scheduled(db, config.load(), now=dt.datetime(2026, 5, 20, 9, 0, tzinfo=TZ), notify=notify) is None
    monkeypatch.delenv("REPORT_SCHEDULE")

    # Disabled via DB override
    report.set_schedule(db, False, "08:15")
    assert report.maybe_run_scheduled(db, config.load(), now=dt.datetime(2026, 5, 20, 9, 0, tzinfo=TZ), notify=notify) is None
    report.clear_schedule(db)

    # Before scheduled time
    assert report.maybe_run_scheduled(db, config.load(), now=dt.datetime(2026, 5, 20, 8, 14, tzinfo=TZ), notify=notify) is None

    # No API key: silent skip (does not notify or mark last_run_date)
    monkeypatch.delenv("OPENAI_API_KEY")
    assert report.maybe_run_scheduled(db, config.load(), now=dt.datetime(2026, 5, 20, 8, 15, tzinfo=TZ), notify=notify) is None
    assert notes == [] and report.effective_schedule(db, config.load())["last_run_date"] is None

    # Misconfigured provider (two keys, no provider): notifies once and records last_run_date
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")
    out_err = report.maybe_run_scheduled(db, config.load(), now=dt.datetime(2026, 5, 20, 8, 15, tzinfo=TZ), notify=notify)
    assert out_err and "multiple report API keys" in out_err["error"]
    assert len(notes) == 1 and notes[0][0] == "Polestar report failed"
    # Second check same day does not re-run
    assert report.maybe_run_scheduled(db, config.load(), now=dt.datetime(2026, 5, 20, 18, 0, tzinfo=TZ), notify=notify) is None
    assert len(notes) == 1

    # Next day with one key: generates due W20, grading fails (kept, NOT notified)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    replies = iter([
        httpx.Response(200, json={"choices": [{"message": {"content": "## Scheduled W20"}}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]}),
    ])
    out = report.maybe_run_scheduled(
        db, config.load(), now=dt.datetime(2026, 5, 21, 8, 15, tzinfo=TZ),
        notify=notify, http=_mock_http(lambda req: next(replies)),
    )
    assert out["results"][0]["period"] == "2026-W20" and out["results"][0]["status"] == "generated"
    assert report.get(db, "2026-W20")["markdown"] == "## Scheduled W20"
    assert len(notes) == 1

    # Generation failure on another day notifies without DB data
    monkeypatch.setattr(report.time, "sleep", lambda _: None)
    n = 300
    n += 1; snap(db, n, "odometer", epoch(20, 7), odometerMeters=5_200_000)
    n += 1; snap(db, n, "odometer", epoch(20, 7, 20), odometerMeters=5_210_000)
    n += 1; snap(db, n, "availability", epoch(20, 7), usageMode="USAGE_MODE_DRIVING")
    n += 1; snap(db, n, "availability", epoch(20, 7, 20), usageMode="USAGE_MODE_INACTIVE")
    db.commit()
    bad = _mock_http(lambda req: httpx.Response(500, json={"error": {"message": "server down"}}))
    out_fail = report.maybe_run_scheduled(
        db, config.load(), now=dt.datetime(2026, 5, 26, 9, 0, tzinfo=TZ),
        notify=notify, http=bad,
    )
    assert out_fail["results"][0]["status"] == "failed"
    assert len(notes) == 2 and "2026-W21" in notes[1][1] and VIN not in notes[1][1]
