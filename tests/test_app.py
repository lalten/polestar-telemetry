"""Headless smoke test of the dashboard on a synthetic database (made-up places, no real data)."""

import time
from pathlib import Path
from typing import Never

import pytest
import streamlit as st
import streamlit.testing.v1.local_script_runner as lsr
from streamlit.testing.v1 import AppTest

from polestar import auth, collect, costs, derive, path, report, settings, webhook
from tests import synthetic_db


@pytest.fixture(scope="module")
def demo_db(tmp_path_factory: pytest.TempPathFactory) -> str:
    path = str(tmp_path_factory.mktemp("demo") / "demo.db")
    db = collect.connect(path)
    for _ts, domain, payload in sorted(synthetic_db.build(time.time() - 120), key=lambda e: e[0]):
        collect.store(db, synthetic_db.VIN, domain, payload)
    db.commit()
    return path


@pytest.fixture
def app(demo_db: str, monkeypatch: pytest.MonkeyPatch) -> AppTest:
    monkeypatch.setattr(collect, "DB_PATH", demo_db)
    monkeypatch.setenv("CONFIG_PATH", str(Path(__file__).parent / "synthetic_config.toml"))
    monkeypatch.setenv("AUTH_ADMINS", "owner@example.com")
    monkeypatch.setattr(auth, "configured", lambda: True)
    monkeypatch.setattr(report, "load_dotenv", lambda: None)
    for var in (
        "REPORT_ANTHROPIC_API_KEY",
        "REPORT_OPENAI_API_KEY",
        "REPORT_GEMINI_API_KEY",
        "REPORT_MISTRAL_API_KEY",
        "REPORT_XAI_API_KEY",
        "REPORT_PROVIDER",
        "REPORT_MODEL",
        "REPORT_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    at = AppTest.from_file(str(Path(__file__).parent.parent / "app.py"), default_timeout=120)
    at.user = {"is_logged_in": True, "email": "owner@example.com", "email_verified": True}
    return at


def test_dashboard_renders_without_exceptions(app: AppTest) -> None:
    at = app.run()
    assert not at.exception
    assert [t.label for t in at.tabs][:9] == [
        "Now",
        "Report",
        "Trips",
        "Charging",
        "Battery",
        "Insights",
        "Path",
        "Air",
        "Data",
    ]


def test_report_tab_is_hidden_when_the_integration_is_disabled(
    app: AppTest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "off.toml"
    cfg.write_text(
        (Path(__file__).parent / "synthetic_config.toml").read_text().replace("enabled = true", "enabled = false")
    )
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    at = app.run()
    assert not at.exception
    assert [t.label for t in at.tabs] == [
        "Now",
        "Trips",
        "Charging",
        "Battery",
        "Insights",
        "Path",
        "Air",
        "Data",
        "Users",
        "Settings",
    ]


def test_battery_capacity_persists_in_settings_not_a_module_global(app: AppTest, demo_db: str) -> None:
    default = derive.BATTERY_KWH
    at = app.run()
    at.number_input(key="set_battery_kwh").set_value(60.0)
    next(b for b in at.button if b.label == "Save general").click().run()
    assert not at.exception
    assert derive.BATTERY_KWH == default
    with collect.connect(demo_db) as db:
        assert settings.load_overrides(db)["battery_kwh"] == 60.0


def test_data_tab_shows_webhook_domains(app: AppTest, demo_db: str) -> None:
    t = int(time.time() * 1000)
    body = {"apiVersion": "2.1", "timestamp": t, "speed": 12.5, "drivingPoints": [{"driving_point_epoch_time": t}]}
    with collect.connect(demo_db) as db:
        webhook.ingest(db, synthetic_db.VIN, body)
    st.cache_data.clear()
    try:
        at = app.run()
        assert not at.exception
        table = next(d.value for d in at.dataframe if "snapshots" in d.value.columns).set_index("domain")
        assert table.loc[webhook.LIVE, "snapshots"] == table.loc[webhook.POINT, "snapshots"] == 1
        assert webhook.CHARGE not in table.index  # no rows yet: not listed
        pick = next(s for s in at.selectbox if s.label == "Latest raw payload")
        pick.select(webhook.LIVE).run()
        assert not at.exception
        assert any('"speed": 12.5' in j.value for j in at.json)
    finally:
        with collect.connect(demo_db) as db:
            db.execute("DELETE FROM snapshots WHERE domain LIKE 'carStatsViewer%'")
        st.cache_data.clear()


def test_unconfigured_oidc_blocks_dashboard(app: AppTest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "configured", lambda: False)
    st.cache_data.clear()
    monkeypatch.setattr(derive, "load", lambda *_: pytest.fail("telemetry read without auth config"))
    at = app.run()
    assert not at.exception
    assert len(at.tabs) == 0 and not at.metric and not at.segmented_control
    assert any("Authentication is not configured" in e.value for e in at.error)


def test_cost_can_be_set_and_reset_as_admin(app: AppTest, demo_db: str) -> None:
    at = app.run()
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


def test_location_can_be_set_and_reset_as_admin(app: AppTest, demo_db: str) -> None:
    at = app.run()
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


def test_report_tab_warns_about_a_failed_report_of_the_period_kind(app: AppTest, demo_db: str) -> None:
    with collect.connect(demo_db) as db:
        report.record_failure(db, "2026-02", "failed while generating the report (exit 1)")
    try:
        at = app.run()  # default period 30 days: monthly reports
        assert not at.exception
        assert any(
            "monthly report for February 2026" in w.value and "failed while generating the report" in w.value
            for w in at.warning
        )
        at.segmented_control(key="period").set_value(7).run()  # a monthly failure is not shown with the weekly reports
        assert not any("February 2026" in w.value for w in at.warning)
    finally:
        with collect.connect(demo_db) as db:
            db.execute("DELETE FROM report_failures")
            db.commit()


def test_report_tab_follows_the_period(app: AppTest, demo_db: str) -> None:
    with collect.connect(demo_db) as db:
        report.store(db, "2026-W40", "## A test week", {"driving": {"trips": 1}}, "sonnet")
        report.store(db, "2026-Q3", "## A test quarter", {}, "sonnet")
    try:
        at = app.run()
        assert any("No monthly report yet" in i.value for i in at.info)  # 30 days: none stored
        at.segmented_control(key="period").set_value(7).run()
        assert any("A test week" in m.value for m in at.markdown)
        at.segmented_control(key="period").set_value(90).run()
        assert any("A test quarter" in m.value for m in at.markdown) and not any(
            "A test week" in m.value for m in at.markdown
        )
        at.segmented_control(key="period").set_value(0).run()  # All: the latest of each kind
        assert any("A test week" in m.value for m in at.markdown) and any(
            "A test quarter" in m.value for m in at.markdown
        )
        with collect.connect(demo_db) as db:
            report.store(db, "2026-W41", "## A better week", {"driving": {"trips": 2}}, "sonnet")
        at.segmented_control(key="period").set_value(0).run()  # All: the latest week wins
        assert any("A better week" in m.value for m in at.markdown) and not any(
            "A test week" in m.value for m in at.markdown
        )
        assert any("Latest week" in c.value for c in at.caption)
        at.segmented_control(key="period").set_value(1).run()
        assert any("Reports start at 7 days" in c.value for c in at.caption)
        assert not at.exception
    finally:
        with collect.connect(demo_db) as db:
            db.execute("DELETE FROM reports")
            db.commit()


def test_period_can_be_the_last_day(app: AppTest) -> None:
    at = app.run()
    sel = at.segmented_control(key="period")
    assert sel.options[0] == "1 day" and sel.value == 30
    sel.set_value(1).run()
    assert not at.exception


def test_oidc_login_gate_blocks_logged_out_unverified_and_unauthorized(
    app: AppTest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth, "configured", lambda: True)
    monkeypatch.setenv("AUTH_ADMINS", "owner@example.com")

    # Logged out
    app.user = {"is_logged_in": False}
    at = app.run()
    assert not at.exception
    assert len(at.tabs) == 0 and not at.metric and not at.segmented_control
    assert [b.label for b in at.button] == ["Sign in"]

    # Logged in without email
    app.user = {"is_logged_in": True, "sub": "abc"}
    at = app.run()
    assert not at.exception and len(at.tabs) == 0
    assert any("verified email" in e.value for e in at.error)
    assert [b.label for b in at.button] == ["Sign out"]

    # Logged in with email_verified=False
    app.user = {"is_logged_in": True, "email": "owner@example.com", "email_verified": False}
    at = app.run()
    assert not at.exception and len(at.tabs) == 0
    assert any("verified email" in e.value for e in at.error)
    assert [b.label for b in at.button] == ["Sign out"]

    # Logged in with unauthorized email
    app.user = {"is_logged_in": True, "email": "stranger@example.com", "email_verified": True}
    at = app.run()
    assert not at.exception and len(at.tabs) == 0
    assert any("not authorized" in e.value for e in at.error)
    assert [b.label for b in at.button] == ["Sign out"]


def test_invited_viewer_can_read_but_not_edit(app: AppTest, demo_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPORT_ANTHROPIC_API_KEY", "ant-key")
    with collect.connect(demo_db) as db:
        auth.upsert_user(db, "viewer@example.com", is_admin=False, cfg={"auth": {"admins": ["owner@example.com"]}})
    try:
        app.user = {"is_logged_in": True, "email": "viewer@example.com", "email_verified": True}
        at = app.run()
        assert not at.exception
        assert [t.label for t in at.tabs] == [
            "Now",
            "Report",
            "Trips",
            "Charging",
            "Battery",
            "Insights",
            "Path",
            "Air",
            "Data",
        ]
        assert any("Viewer" in c.value for c in at.sidebar.caption)
        assert [b for b in at.sidebar.button if b.label == "Sign out"]
        assert any("Admin access is required" in c.value for c in at.caption)
        assert not [
            b
            for b in at.button
            if b.label in ("Save", "Save label", "Generate report", "Run due reports", "Save schedule", "Add user")
        ]
    finally:
        with collect.connect(demo_db) as db:
            db.execute("DELETE FROM users")
            db.commit()


def test_now_fragment_gates_revoked_viewer(app: AppTest, demo_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with collect.connect(demo_db) as db:
        auth.upsert_user(db, "viewer@example.com", is_admin=False, cfg={"auth": {"admins": ["owner@example.com"]}})
    try:
        app.user = {"is_logged_in": True, "email": "viewer@example.com", "email_verified": True}
        at = app.run()
        assert not at.exception and len(at.tabs) >= 7
        frag_id = next(iter(at._fragment_storage._fragments))
        with collect.connect(demo_db) as db:
            auth.remove_user(db, "viewer@example.com", cfg={"auth": {"admins": ["owner@example.com"]}})
        st.cache_data.clear()
        monkeypatch.setattr(derive, "load", lambda *_: pytest.fail("telemetry read after access revoked"))
        orig = lsr.RerunData
        monkeypatch.setattr(
            lsr,
            "RerunData",
            lambda *a, **kw: orig(*a, **kw, fragment_id_queue=[frag_id], is_fragment_scoped_rerun=True),
        )
        at.run()
        assert not at.exception and len(at.tabs) == 0 and not at.metric
        assert any("not authorized" in e.value for e in at.error)
    finally:
        with collect.connect(demo_db) as db:
            db.execute("DELETE FROM users")
            db.commit()


def test_users_tab_invite_promote_demote_and_remove(app: AppTest, demo_db: str) -> None:
    try:
        at = app.run()
        assert not at.exception
        assert [t.label for t in at.tabs][-2:] == ["Users", "Settings"]
        assert any("owner@example.com · you" in m.value for m in at.markdown)
        assert not [b for b in at.button if b.label == "Remove"]

        # Invite viewer
        next(t for t in at.text_input if t.label == "Email").set_value("Driver@Example.com")
        next(b for b in at.button if b.label == "Add user").click().run()
        assert not at.exception
        assert any("Added driver@example.com." in s.value for s in at.success)
        with collect.connect(demo_db) as db:
            assert (user := auth.get_user(db, "driver@example.com")) and user["is_admin"] is False

        # Promote to admin
        next(b for b in at.button if b.key == "user_role_driver@example.com").click().run()
        assert not at.exception
        with collect.connect(demo_db) as db:
            assert (user := auth.get_user(db, "driver@example.com")) and user["is_admin"] is True

        # Demote back to viewer
        next(b for b in at.button if b.key == "user_role_driver@example.com").click().run()
        assert not at.exception
        with collect.connect(demo_db) as db:
            assert (user := auth.get_user(db, "driver@example.com")) and user["is_admin"] is False

        # Remove user
        next(b for b in at.button if b.key == "user_rm_driver@example.com").click().run()
        assert not at.exception
        with collect.connect(demo_db) as db:
            assert auth.get_user(db, "driver@example.com") is None
    finally:
        with collect.connect(demo_db) as db:
            db.execute("DELETE FROM users")
            db.commit()


def test_place_labels_can_be_set_and_removed(app: AppTest, demo_db: str) -> None:
    at = app.run()
    assert not at.exception
    pick = at.selectbox(key="path_label_pick")
    auto = pick.options[0]
    assert auto.startswith("Place ")
    next(t for t in at.text_input if t.label == "Label").set_value("Gym")
    next(b for b in at.button if b.label == "Save label").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        assert list(path.load_labels(db).values()) == ["Gym"]
    assert any(
        o.startswith("Gym (") for o in at.selectbox(key="path_label_pick").options
    )  # the label replaced the automatic name
    next(b for b in at.button if b.label == "Remove label").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        assert path.load_labels(db) == {}


def test_timezone_change_refreshes_dashboard(
    app: AppTest, demo_db: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = (Path(__file__).parent / "synthetic_config.toml").read_text()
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


def test_negative_tariff_cost_clamps_manual_input_to_zero(
    app: AppTest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "neg.toml"
    cfg.write_text('timezone = "Europe/Stockholm"\n[pricing]\ndefault_price_per_kwh = -0.10\n')
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    at = app.run()
    assert not at.exception
    assert any("€-" in c.value for c in at.caption)
    assert next(n for n in at.number_input if n.label == "Total paid (€)").value == 0.0


def test_air_tab_with_aqi_only_readings_renders_cleanly(
    app: AppTest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = str(tmp_path / "aqi_only.db")
    now = int(time.time()) - 120
    with collect.connect(path) as db:
        for days_back, aqi in ((1, 18), (0, 22)):
            t = now - days_back * 86400
            collect.store(
                db,
                synthetic_db.VIN,
                "preCleaning",
                {"timestamp": {"seconds": t}, "measuredAirQualityIndex": aqi, "measurementDate": {"seconds": t}},
            )
        db.commit()
    monkeypatch.setattr(collect, "DB_PATH", path)
    at = app.run()
    assert not at.exception
    assert any("Trends appear once a few readings are stored" in i.value for i in at.info)
    assert any(m.label == "PM2.5" and m.value == "—" for m in at.metric)
    assert any(m.label == "Car's air index" and m.value == "22" for m in at.metric)


def _clear_reports(demo_db: str) -> None:
    with collect.connect(demo_db) as db:
        db.execute("DELETE FROM reports")
        db.execute("DELETE FROM report_failures")
        db.execute("DELETE FROM report_schedule")
        db.commit()


def test_report_trigger_without_api_key_shows_hint(app: AppTest) -> None:
    at = app.run()
    assert not at.exception
    assert any("no report API key found" in c.value for c in at.caption)
    assert not [b for b in at.button if b.label in ("Generate report", "Regenerate report", "Run due reports")]


def test_report_trigger_generates_and_switches_to_regenerate(
    app: AppTest, demo_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPORT_ANTHROPIC_API_KEY", "ant-key")
    calls = []

    def fake_llm(
        prompt: str, provider: str, model: str, api_key: str, base_url: str | None = None, http: object = None
    ) -> str:
        calls.append(prompt)
        return "## Synthetic month\n- Smooth driving."

    monkeypatch.setattr(report, "call_llm", fake_llm)
    try:
        at = app.run()
        assert not at.exception
        next(b for b in at.button if b.label == "Generate report").click().run()
        assert not at.exception
        assert len(calls) == 1
        assert any("Synthetic month" in m.value for m in at.markdown)
        assert any("Generated monthly report" in s.value for s in at.success)
        assert [b for b in at.button if b.label == "Regenerate report"]
        with collect.connect(demo_db) as db:
            rows = report.list_reports(db, "month")
            assert len(rows) == 1
    finally:
        _clear_reports(demo_db)


def test_report_trigger_failures_record_or_preserve(
    app: AppTest, demo_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPORT_ANTHROPIC_API_KEY", "ant-key")

    def boom(
        prompt: str, provider: str, model: str, api_key: str, base_url: str | None = None, http: object = None
    ) -> Never:
        raise RuntimeError("anthropic API returned HTTP 500: boom")

    monkeypatch.setattr(report, "call_llm", boom)
    try:
        at = app.run()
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
            assert (got := report.get(db, target)) and got["markdown"] == "## Existing report"
    finally:
        _clear_reports(demo_db)


def test_report_trigger_all_view_runs_due_reports(app: AppTest, demo_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPORT_OPENAI_API_KEY", "oai-key")

    def fake_llm(
        prompt: str, provider: str, model: str, api_key: str, base_url: str | None = None, http: object = None
    ) -> str:
        return "## Due report\n- Solid."

    monkeypatch.setattr(report, "call_llm", fake_llm)
    try:
        at = app.run()
        at.segmented_control(key="period").set_value(0).run()
        assert not at.exception
        btn = next(b for b in at.button if b.label == "Run due reports")
        btn.click().run()
        assert not at.exception
        assert any("Due report" in m.value for m in at.markdown)
        assert any("Generated " in s.value for s in at.success)
    finally:
        _clear_reports(demo_db)


def test_report_schedule_can_be_updated_as_admin(app: AppTest, demo_db: str) -> None:
    try:
        at = app.run()
        assert not at.exception
        in_tabs = {t.label for t in at.tabs if any(w.key == "report_sched_enabled" for w in t.toggle)}
        assert in_tabs == {"Settings"}
        at.toggle(key="report_sched_enabled").set_value(False).run()
        next(b for b in at.button if b.label == "Save schedule").click().run()
        assert not at.exception
        assert any("Automatic reports turned off." in s.value for s in at.success)
        assert any("Automatic reports are off." in c.value for c in at.caption)
        with collect.connect(demo_db) as db:
            sched = report.effective_schedule(db)
            assert sched == {"enabled": False, "cadence": "weekly", "last_run_date": None}

        at.toggle(key="report_sched_enabled").set_value(True).run()
        at.segmented_control(key="report_sched_cadence").set_value("monthly").run()
        next(b for b in at.button if b.label == "Save schedule").click().run()
        assert not at.exception
        assert any("Monthly · 1st of each month at 00:00" in c.value for c in at.caption)
        with collect.connect(demo_db) as db:
            sched = report.effective_schedule(db)
            assert sched == {"enabled": True, "cadence": "monthly", "last_run_date": None}
    finally:
        _clear_reports(demo_db)
