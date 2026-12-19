"""Headless smoke test of the dashboard on a synthetic database (made-up places, no real data)."""
import time
from pathlib import Path

import pytest
import streamlit as st
import streamlit.testing.v1.local_script_runner as lsr
from streamlit.testing.v1 import AppTest

from demo import make_demo_db
from polestar import admin, collect, costs, derive, place_labels, report


@pytest.fixture(scope="module")
def demo_db(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("demo") / "demo.db")
    db = collect.connect(path)
    for ts, domain, payload in sorted(make_demo_db.build(time.time() - 120), key=lambda e: e[0]):
        collect.store(db, make_demo_db.VIN, domain, payload)
    db.commit()
    return path


@pytest.fixture
def app(demo_db, monkeypatch):
    monkeypatch.setattr(collect, "DB_PATH", demo_db)
    monkeypatch.setenv("CONFIG_PATH", str(Path(__file__).parent.parent / "demo" / "config.toml"))
    monkeypatch.delenv("POLESTAR_MOCK", raising=False)
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    monkeypatch.setattr(report, "load_dotenv", lambda: None)
    for var in (
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
        "MISTRAL_API_KEY", "XAI_API_KEY", "REPORT_PROVIDER", "REPORT_MODEL", "REPORT_BASE_URL", "REPORT_SCHEDULE",
    ):
        monkeypatch.delenv(var, raising=False)
    admin._fails.clear()
    return AppTest.from_file(str(Path(__file__).parent.parent / "app.py"), default_timeout=120)


def test_dashboard_renders_without_exceptions(app):
    at = app.run()
    assert not at.exception
    assert [t.label for t in at.tabs][:9] == ["Now", "Report", "Trips", "Charging", "Battery", "Insights", "Path", "Air", "Data"]


def test_report_tab_is_hidden_when_the_integration_is_disabled(app, tmp_path, monkeypatch):
    cfg = tmp_path / "off.toml"
    cfg.write_text((Path(__file__).parent.parent / "demo" / "config.toml").read_text().replace("[report]", "[report]\nenabled = false"))
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    at = app.run()
    assert not at.exception
    assert [t.label for t in at.tabs] == ["Now", "Trips", "Charging", "Battery", "Insights", "Path", "Air", "Data"]


def test_mock_tabs_only_with_the_mock_flag(app, monkeypatch):
    monkeypatch.setenv("POLESTAR_MOCK", "1")
    at = app.run()
    assert not at.exception
    assert [t.label for t in at.tabs][9:] == ["Compare (mock)"]


def test_demo_ribbon_only_in_the_demo(app, monkeypatch):
    monkeypatch.delenv("POLESTAR_DEMO", raising=False)
    assert not any('class="demo-ribbon"' in m.value for m in app.run().markdown)
    monkeypatch.setenv("POLESTAR_DEMO", "1")
    at = app.run()
    assert not at.exception
    assert any('class="demo-ribbon"' in m.value and "#quick-start" in m.value for m in at.markdown)


def test_battery_capacity_is_per_session_not_a_module_global(app):
    default = derive.BATTERY_KWH
    at = app.run()
    at.sidebar.number_input(key="battery_kwh").set_value(60.0).run()
    assert not at.exception
    assert derive.BATTERY_KWH == default


def unlock(at, password="s3cret"):
    next(t for t in at.text_input if t.label == "Admin password").set_value(password)
    next(b for b in at.button if b.label == "Unlock").click()
    return at.run()


def test_cost_editing_needs_the_admin_password(app, demo_db):
    at = app.run()
    assert not [n for n in at.number_input if n.label == "Total paid (€)"]     # locked: no amount field, no Save
    assert not [b for b in at.button if b.label == "Save"]
    at = unlock(at, "wrong")
    assert any("Wrong password." in e.value for e in at.error)
    assert not [b for b in at.button if b.label == "Save"]
    with collect.connect(demo_db) as db:
        assert costs.load(db) == {}


def test_editing_is_off_without_a_configured_password(app, monkeypatch):
    monkeypatch.delenv("ADMIN_PASSWORD")
    at = app.run()
    assert not at.exception
    assert any("Editing is off" in c.value for c in at.caption)
    assert not [b for b in at.button if b.label in ("Save", "Unlock")]


def test_cost_can_be_set_and_reset_once_unlocked(app, demo_db):
    at = unlock(app.run())
    assert not at.exception
    amount = next(n for n in at.number_input if n.label == "Total paid (€)")
    amount.set_value(12.34).run()
    next(b for b in at.button if b.label == "Save").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        saved = costs.load(db)
    assert list(saved.values()) == [12.34]
    assert any("€12.34 (entered manually)" in c.value for c in at.caption)
    next(b for b in at.button if b.label == "Use estimate").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        assert costs.load(db) == {}
    next(b for b in at.button if b.label == "Lock").click().run()
    assert [b for b in at.button if b.label == "Unlock"] and not [b for b in at.button if b.label == "Save"]


def test_location_can_be_set_and_reset_once_unlocked(app, demo_db):
    at = app.run()
    assert not [s for s in at.selectbox if s.label == "Location"]            # locked: no location picker
    at = unlock(at)
    pick = next(s for s in at.selectbox if s.label == "Location")
    pick.set_value("Other place…").run()
    next(t for t in at.text_input if t.label == "Name").set_value("Roadside charger").run()
    next(b for b in at.button if b.label == "Save location").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        assert list(costs.load_locations(db).values()) == ["Roadside charger"]
    assert any("Roadside charger (set manually)" in c.value for c in at.caption)
    next(b for b in at.button if b.label == "Use detected").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        assert costs.load_locations(db) == {}


def test_report_tab_warns_about_a_failed_report_of_the_period_kind(app, demo_db):
    with collect.connect(demo_db) as db:
        report.record_failure(db, "2026-02", "failed while generating the report (exit 1)")
    try:
        at = app.run()                                         # default period 30 days: monthly reports
        assert not at.exception
        assert any("monthly report for February 2026" in w.value and "failed while generating the report" in w.value for w in at.warning)
        at.segmented_control(key="period").set_value(7).run()  # a monthly failure is not shown with the weekly reports
        assert not any("February 2026" in w.value for w in at.warning)
    finally:
        with collect.connect(demo_db) as db:
            db.execute("DELETE FROM report_failures")
            db.commit()


def test_report_tab_follows_the_period(app, demo_db):
    with collect.connect(demo_db) as db:
        report.store(db, "2026-W40", "## A test week", {"driving": {"trips": 1}}, "sonnet")
        report.store(db, "2026-Q3", "## A test quarter", {}, "sonnet")
    try:
        at = app.run()
        assert any("No monthly report yet" in i.value for i in at.info)            # 30 days: none stored
        at.segmented_control(key="period").set_value(7).run()
        assert any("A test week" in m.value for m in at.markdown)
        at.segmented_control(key="period").set_value(90).run()
        assert any("A test quarter" in m.value for m in at.markdown) and not any("A test week" in m.value for m in at.markdown)
        at.segmented_control(key="period").set_value(0).run()                     # All: the latest of each kind
        assert any("A test week" in m.value for m in at.markdown) and any("A test quarter" in m.value for m in at.markdown)
        with collect.connect(demo_db) as db:
            report.store(db, "2026-W41", "## A better week", {"driving": {"trips": 2}}, "sonnet")
            report.store_grade(db, "2026-W41", 9, "Spots the peak-rate habit.")
            report.store_grade(db, "2026-W40", 5, "Flat.")
        at.segmented_control(key="period").set_value(0).run()                     # All: the best graded week wins
        assert any("A better week" in m.value for m in at.markdown) and not any("A test week" in m.value for m in at.markdown)
        assert any("Best week" in c.value and "9/10: Spots the peak-rate habit." in c.value for c in at.caption)
        at.segmented_control(key="period").set_value(1).run()
        assert any("Reports start at 7 days" in c.value for c in at.caption)
        assert not at.exception
    finally:
        with collect.connect(demo_db) as db:
            db.execute("DELETE FROM reports")
            db.commit()


def test_period_can_be_the_last_day(app):
    at = app.run()
    sel = at.segmented_control(key="period")
    assert sel.options[0] == "1 day" and sel.value == 30
    sel.set_value(1).run()
    assert not at.exception


def test_login_page_gates_the_dashboard_when_a_password_is_set(app, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "view")
    at = app.run()
    assert not at.exception
    assert len(at.tabs) == 0 and not at.metric and not at.segmented_control     # nothing of the dashboard
    at.text_input[0].input("wrong")
    at.button[0].click().run()
    assert any("Wrong password" in e.value for e in at.error) and len(at.tabs) == 0
    at.text_input[0].input("view")
    at.button[0].click().run()
    assert not at.exception and len(at.tabs) >= 7
    sign_out = next(b for b in at.sidebar.button if b.label == "Sign out")
    sign_out.click().run()
    assert len(at.tabs) == 0


def test_no_login_page_without_a_dashboard_password(app, monkeypatch):
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    at = app.run()
    assert len(at.tabs) >= 7 and not [b for b in at.sidebar.button if b.label == "Sign out"]


def test_now_fragment_gates_expired_viewer_session(app, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "view")
    app.session_state["viewer_until"] = time.time() + 60
    at = app.run()
    assert not at.exception and len(at.tabs) >= 7
    frag_id = next(iter(at._fragment_storage._fragments))
    at.session_state["viewer_until"] = time.time() - 10
    st.cache_data.clear()
    monkeypatch.setattr(derive, "load", lambda *_: pytest.fail("telemetry read while locked"))
    orig = lsr.RerunData
    monkeypatch.setattr(lsr, "RerunData", lambda *a, **kw: orig(*a, **kw, fragment_id_queue=[frag_id], is_fragment_scoped_rerun=True))
    at.run()
    assert not at.exception and len(at.tabs) == 0 and not at.metric and [t.label for t in at.text_input] == ["Password"]


def test_place_labels_need_the_admin_password_then_can_be_set_and_removed(app, demo_db):
    at = app.run()
    assert not [b for b in at.button if b.label == "Save label"]                  # locked
    at = unlock(at)
    assert not at.exception
    pick = at.selectbox(key="path_label_pick")
    auto = pick.options[0]
    assert auto.startswith("Place ")
    next(t for t in at.text_input if t.label == "Label").set_value("Gym")
    next(b for b in at.button if b.label == "Save label").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        assert list(place_labels.load(db).values()) == ["Gym"]
    assert any(o.startswith("Gym (") for o in at.selectbox(key="path_label_pick").options)     # the label replaced the automatic name
    next(b for b in at.button if b.label == "Remove label").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        assert place_labels.load(db) == {}


def test_timezone_change_refreshes_dashboard(app, demo_db, tmp_path, monkeypatch):
    base = (Path(__file__).parent.parent / "demo" / "config.toml").read_text()
    cfg = tmp_path / "config.toml"
    cfg.write_text(base.replace('timezone = "Europe/Stockholm"', 'timezone = "UTC"'))
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    with collect.connect(demo_db) as db:
        last = derive.load(db, "battery")["time"].iloc[-1]

    at = app.run()
    assert not at.exception and any(f"Last battery event {last:%d %b %H:%M}" in c.value for c in at.caption)

    cfg.write_text(base.replace('timezone = "Europe/Stockholm"', 'timezone = "Asia/Tokyo"'))
    at = app.run()
    tokyo = last.tz_convert("Asia/Tokyo")
    assert not at.exception and any(f"Last battery event {tokyo:%d %b %H:%M}" in c.value for c in at.caption)
    assert not any(f"Last battery event {last:%d %b %H:%M}" in c.value for c in at.caption)


def test_negative_tariff_cost_clamps_manual_input_to_zero(app, tmp_path, monkeypatch):
    cfg = tmp_path / "neg.toml"
    cfg.write_text('timezone = "Europe/Stockholm"\n[pricing]\ndefault_price_per_kwh = -0.10\n')
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    at = unlock(app.run())
    assert not at.exception
    assert any("€-" in c.value for c in at.caption)
    assert next(n for n in at.number_input if n.label == "Total paid (€)").value == 0.0


def test_air_tab_with_aqi_only_readings_renders_cleanly(app, tmp_path, monkeypatch):
    path = str(tmp_path / "aqi_only.db")
    now = int(time.time()) - 120
    with collect.connect(path) as db:
        for days_back, aqi in ((1, 18), (0, 22)):
            t = now - days_back * 86400
            collect.store(db, make_demo_db.VIN, "preCleaning",
                          {"timestamp": {"seconds": t}, "measuredAirQualityIndex": aqi, "measurementDate": {"seconds": t}})
        db.commit()
    monkeypatch.setattr(collect, "DB_PATH", path)
    at = app.run()
    assert not at.exception
    assert any("Trends appear once a few readings are stored" in i.value for i in at.info)
    assert any(m.label == "PM2.5" and m.value == "—" for m in at.metric)
    assert any(m.label == "Car's air index" and m.value == "22" for m in at.metric)


def _clear_reports(demo_db):
    with collect.connect(demo_db) as db:
        db.execute("DELETE FROM reports")
        db.execute("DELETE FROM report_failures")
        db.execute("DELETE FROM report_schedule")
        db.commit()


def test_report_trigger_is_gated_by_admin_password(app, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")
    at = app.run()
    assert not at.exception
    assert not [b for b in at.button if b.label in ("Generate report", "Regenerate report", "Run due reports")]

    monkeypatch.delenv("ADMIN_PASSWORD")
    at = app.run()
    assert not at.exception
    assert any("Report generation from the dashboard is off" in c.value for c in at.caption)
    assert not [b for b in at.button if b.label in ("Generate report", "Regenerate report", "Run due reports", "Unlock")]


def test_report_trigger_without_api_key_shows_hint(app):
    at = unlock(app.run())
    assert not at.exception
    assert any("no report API key found" in c.value for c in at.caption)
    assert not [b for b in at.button if b.label in ("Generate report", "Regenerate report", "Run due reports")]


def test_report_trigger_generates_and_switches_to_regenerate(app, demo_db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")
    calls = []

    def fake_llm(prompt, provider, model, api_key, base_url=None, http=None):
        calls.append(prompt)
        return '{"score": 8, "reason": "Sharp summary."}' if "You grade" in prompt else "## Synthetic month\n- Smooth driving."

    monkeypatch.setattr(report, "call_llm", fake_llm)
    try:
        at = unlock(app.run())
        assert not at.exception
        next(b for b in at.button if b.label == "Generate report").click().run()
        assert not at.exception
        assert len(calls) == 2
        assert any("Synthetic month" in m.value for m in at.markdown)
        assert any("Generated monthly report" in s.value for s in at.success)
        assert [b for b in at.button if b.label == "Regenerate report"]
        with collect.connect(demo_db) as db:
            rows = report.list_reports(db, "month")
            assert len(rows) == 1
            assert report.get(db, rows[0]["week"])["score"] == 8
    finally:
        _clear_reports(demo_db)


def test_report_trigger_failures_record_or_preserve(app, demo_db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")

    def boom(prompt, provider, model, api_key, base_url=None, http=None):
        raise RuntimeError("anthropic API returned HTTP 500: boom")

    monkeypatch.setattr(report, "call_llm", boom)
    try:
        at = unlock(app.run())
        next(b for b in at.button if b.label == "Generate report").click().run()
        assert not at.exception
        assert any("could not be written" in w.value and "HTTP 500" in w.value for w in at.warning)
        with collect.connect(demo_db) as db:
            fail = report.latest_failure(db, "month")
            assert fail is not None
            target = fail["week"]
            report.store(db, target, "## Existing report", {"driving": {"trips": 1}}, "anthropic/claude-sonnet-5-5")

        at = app.run()
        assert [b for b in at.button if b.label == "Regenerate report"]
        next(b for b in at.button if b.label == "Regenerate report").click().run()
        assert not at.exception
        assert any("Could not regenerate" in e.value and "existing report was kept" in e.value for e in at.error)
        assert any("Existing report" in m.value for m in at.markdown)
        with collect.connect(demo_db) as db:
            assert report.get(db, target)["markdown"] == "## Existing report"
    finally:
        _clear_reports(demo_db)


def test_report_trigger_keeps_report_when_grading_fails(app, demo_db, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")

    def fake_llm(prompt, provider, model, api_key, base_url=None, http=None):
        return "not json" if "You grade" in prompt else "## Ungraded month\n- Good run."

    monkeypatch.setattr(report, "call_llm", fake_llm)
    try:
        at = unlock(app.run())
        next(b for b in at.button if b.label == "Generate report").click().run()
        assert not at.exception
        assert any("Ungraded month" in m.value for m in at.markdown)
        assert any("could not grade it" in w.value for w in at.warning)
    finally:
        _clear_reports(demo_db)


def test_report_trigger_all_view_runs_due_reports(app, demo_db, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")

    def fake_llm(prompt, provider, model, api_key, base_url=None, http=None):
        return '{"score": 9, "reason": "Nice."}' if "You grade" in prompt else "## Due report\n- Solid."

    monkeypatch.setattr(report, "call_llm", fake_llm)
    try:
        at = unlock(app.run())
        at.segmented_control(key="period").set_value(0).run()
        assert not at.exception
        btn = next(b for b in at.button if b.label == "Run due reports")
        btn.click().run()
        assert not at.exception
        assert any("Due report" in m.value for m in at.markdown)
        assert any("Generated " in s.value for s in at.success)
    finally:
        _clear_reports(demo_db)


def test_report_schedule_can_be_updated_and_reset_once_unlocked(app, demo_db):
    import datetime as dt
    try:
        at = app.run()
        assert not [b for b in at.button if b.label in ("Save schedule", "Use default")]
        at = unlock(at)
        assert not at.exception
        at.toggle(key="report_sched_enabled").set_value(False).run()
        next(b for b in at.button if b.label == "Save schedule").click().run()
        assert not at.exception
        assert any("Automatic reports turned off." in s.value for s in at.success)
        assert any("Automatic reports are off (set in dashboard)" in c.value for c in at.caption)
        with collect.connect(demo_db) as db:
            sched = report.effective_schedule(db)
            assert sched["enabled"] is False and sched["override"] is True

        at.toggle(key="report_sched_enabled").set_value(True).run()
        at.time_input(key="report_sched_time").set_value(dt.time(10, 30)).run()
        next(b for b in at.button if b.label == "Save schedule").click().run()
        assert not at.exception
        assert any("Daily at 10:30" in c.value and "set in dashboard" in c.value for c in at.caption)
        with collect.connect(demo_db) as db:
            sched = report.effective_schedule(db)
            assert sched["enabled"] is True and sched["time"] == "10:30" and sched["override"] is True

        next(b for b in at.button if b.label == "Use default").click().run()
        assert not at.exception
        assert at.toggle(key="report_sched_enabled").value is True
        assert at.time_input(key="report_sched_time").value == dt.time(8, 15)
        assert any("Daily at 08:15" in c.value and "from config/env" in c.value for c in at.caption)
        with collect.connect(demo_db) as db:
            assert report.effective_schedule(db)["override"] is False
    finally:
        _clear_reports(demo_db)
