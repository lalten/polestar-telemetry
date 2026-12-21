"""Tests for the admin-only Settings tab (non-secret scalar settings)."""

import time
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from polestar import auth, collect, config, derive, report, settings
from tests import synthetic_db


@pytest.fixture
def demo_db(tmp_path: Path) -> str:
    db_path = str(tmp_path / "demo.db")
    with collect.connect(db_path) as db:
        for _, domain, payload in sorted(synthetic_db.build(time.time() - 120), key=lambda e: e[0]):
            collect.store(db, synthetic_db.VIN, domain, payload)
        db.commit()
    return db_path


@pytest.fixture
def app(demo_db: str, monkeypatch: pytest.MonkeyPatch) -> AppTest:
    monkeypatch.setattr(collect, "DB_PATH", demo_db)
    monkeypatch.setenv("CONFIG_PATH", str(Path(__file__).parent / "synthetic_config.toml"))
    monkeypatch.setenv("AUTH_ADMINS", "owner@example.com")
    monkeypatch.setattr(auth, "configured", lambda: True)
    monkeypatch.setattr(report, "load_dotenv", lambda: None)
    for var in (
        "TIMEZONE",
        "BATTERY_KWH",
        "POLESTAR_VIN",
        "POLL_INTERVAL",
        "POLL_INTERVAL_ACTIVE",
        "ALERTS_STALE_HOURS",
        "BACKUP_KEEP",
        "BACKUP_INTERVAL_HOURS",
        "SERVICE_WARN_DAYS",
        "SERVICE_WARN_KM",
        "AIR_GOOD",
        "AIR_MODERATE",
        "CO2_G_PER_KWH",
        "REPORT_ENABLED",
        "REPORT_PROVIDER",
        "REPORT_MODEL",
        "REPORT_BASE_URL",
        "REPORT_ANTHROPIC_API_KEY",
        "REPORT_OPENAI_API_KEY",
        "REPORT_GEMINI_API_KEY",
        "REPORT_MISTRAL_API_KEY",
        "REPORT_XAI_API_KEY",
        "POLESTAR_APP_ID",
        "POLESTAR_SECRET",
        "POLESTAR_ACCOUNT_ID",
        "POLESTAR_M2M_ENDPOINT",
        "ALERTS_HEARTBEAT_URL",
        "ALERTS_NOTIFY_URL",
        "PRICING_DEFAULT_PRICE_PER_KWH",
        "LOCATIONS",
    ):
        monkeypatch.delenv(var, raising=False)
    at = AppTest.from_file(str(Path(__file__).parent.parent / "app.py"), default_timeout=120)
    at.user = {"is_logged_in": True, "email": "owner@example.com", "email_verified": True}
    return at


def test_viewer_does_not_see_settings_tab(app: AppTest, demo_db: str) -> None:
    with collect.connect(demo_db) as db:
        auth.upsert_user(db, "viewer@example.com", is_admin=False, cfg={"auth": {"admins": ["owner@example.com"]}})
    app.user = {"is_logged_in": True, "email": "viewer@example.com", "email_verified": True}
    at = app.run()
    assert not at.exception
    assert "Settings" not in [t.label for t in at.tabs]
    assert "Users" not in [t.label for t in at.tabs]
    assert not [b for b in at.button if b.label.startswith("Save ")]


def test_admin_can_save_and_reset_general_polling_thresholds_reports(app: AppTest, demo_db: str) -> None:
    at = app.run()
    assert not at.exception
    assert [t.label for t in at.tabs][-2:] == ["Users", "Settings"]

    # Sidebar no longer has battery_kwh
    assert not [n for n in at.sidebar.number_input if n.key == "battery_kwh"]

    # General
    at.selectbox(key="set_timezone").set_value("America/New_York")
    at.number_input(key="set_battery_kwh").set_value(82.5)
    at.text_input(key="set_vin").set_value("YSMYKEAE1PB999999")
    next(b for b in at.button if b.label == "Save general").click().run()
    assert not at.exception
    cfg = config.load()
    assert cfg["timezone"] == "America/New_York"
    assert cfg["battery_kwh"] == 82.5
    assert cfg["vin"] == "YSMYKEAE1PB999999"

    # Polling, alerts & backups
    at.number_input(key="set_poll_interval").set_value(600)
    at.number_input(key="set_poll_interval_active").set_value(90)
    at.number_input(key="set_alerts_stale_hours").set_value(12.0)
    at.number_input(key="set_backup_keep").set_value(7)
    at.number_input(key="set_backup_interval_hours").set_value(12.0)
    next(b for b in at.button if b.label == "Save polling").click().run()
    assert not at.exception
    cfg = config.load()
    assert cfg["interval"] == 600
    assert cfg["interval_active"] == 90
    assert cfg["alerts"]["stale_hours"] == 12.0
    assert cfg["backup"]["keep"] == 7
    assert cfg["backup"]["interval_hours"] == 12.0

    # Thresholds & CO2
    at.number_input(key="set_service_warn_days").set_value(45)
    at.number_input(key="set_service_warn_km").set_value(2000)
    at.number_input(key="set_air_good").set_value(10.0)
    at.number_input(key="set_air_moderate").set_value(25.0)
    at.number_input(key="set_co2_g_per_kwh").set_value(55.0)
    next(b for b in at.button if b.label == "Save thresholds").click().run()
    assert not at.exception
    cfg = config.load()
    assert cfg["service"] == {"warn_days": 45, "warn_km": 2000}
    assert cfg["air"] == {"good": 10, "moderate": 25}
    assert cfg["co2_g_per_kwh"] == 55.0

    # Invalid PM2.5 order rejected
    at.number_input(key="set_air_good").set_value(30.0)
    next(b for b in at.button if b.label == "Save thresholds").click().run()
    assert any("Good limit must be lower" in e.value for e in at.error)

    # Reports
    at.selectbox(key="set_report_provider").set_value("anthropic")
    at.text_input(key="set_report_model").set_value("claude-test")
    at.text_input(key="set_report_base_url").set_value("https://proxy.example.com/v1")
    next(b for b in at.button if b.label == "Save reports").click().run()
    assert not at.exception
    cfg = config.load()
    assert cfg["report"]["provider"] == "anthropic"
    assert cfg["report"]["model"] == "claude-test"
    assert cfg["report"]["base_url"] == "https://proxy.example.com/v1"

    # Reset general clears DB overrides
    next(b for b in at.button if b.label == "Reset general").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        ov = settings.load_overrides(db)
    assert "timezone" not in ov and "battery_kwh" not in ov and "polestar.vin" not in ov


def test_admin_can_set_and_clear_secrets_without_echoing_them(
    app: AppTest, demo_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLESTAR_APP_ID", "env-app-id")
    at = app.run()
    assert not at.exception

    # Status reflects env value before override
    assert any("Set via env or config" in t.label for t in at.text_input if t.key == "secret_polestar.app_id")
    assert any("Not set" in t.label for t in at.text_input if t.key == "secret_polestar.secret")

    # Save Polestar secret, LLM API key, and alert URL
    secret_val = "super-secret-polestar-value-123"
    llm_val = "sk-ant-test-secret-456"
    alert_val = "https://ntfy.example.com/private-topic-789"
    csv_val = "webhook-test-password-012"

    at.text_input(key="secret_polestar.secret").set_value(secret_val)
    next(b for b in at.button if b.label == "Save Polestar credentials").click().run()
    assert not at.exception

    at.text_input(key="secret_report.anthropic_api_key").set_value(llm_val)
    next(b for b in at.button if b.label == "Save LLM keys").click().run()
    assert not at.exception

    at.text_input(key="secret_alerts.notify_url").set_value(alert_val)
    next(b for b in at.button if b.label == "Save alert URLs").click().run()
    assert not at.exception

    at.text_input(key="secret_carstatsviewer.username").set_value("car")
    at.text_input(key="secret_carstatsviewer.password").set_value(csv_val)
    next(b for b in at.button if b.label == "Save webhook credentials").click().run()
    assert not at.exception

    # Effective config picks up all four
    cfg = config.load()
    assert cfg["carstatsviewer"] == {"username": "car", "password": csv_val}
    assert cfg["polestar"]["secret"] == secret_val
    assert cfg["polestar"]["app_id"] == "env-app-id"
    assert cfg["report"]["anthropic_api_key"] == llm_val
    assert cfg["alerts"]["notify_url"] == alert_val

    # None of the secret values are echoed back into any rendered text/input/caption/markdown
    rendered_text = " ".join(
        [str(t.value) for t in at.text_input]
        + [m.value for m in at.markdown]
        + [c.value for c in at.caption]
        + [s.value for s in at.success]
    )
    assert secret_val not in rendered_text
    assert llm_val not in rendered_text
    assert alert_val not in rendered_text
    assert csv_val not in rendered_text
    assert "Set in UI" in at.text_input(key="secret_polestar.secret").label

    # Submitting blank inputs leaves existing secrets untouched
    next(b for b in at.button if b.label == "Save Polestar credentials").click().run()
    assert config.load()["polestar"]["secret"] == secret_val

    # Clearing removes override
    at.button(key="clear_polestar.secret").click().run()
    assert not at.exception
    assert config.load()["polestar"]["secret"] is None


def test_admin_can_manage_locations_tariffs_and_default_price(app: AppTest, demo_db: str) -> None:
    at = app.run()
    assert not at.exception

    # Default away price
    at.number_input(key="set_default_price").set_value(0.42)
    next(b for b in at.button if b.label == "Save default price").click().run()
    assert not at.exception
    assert config.load()["default_price"] == 0.42

    # Add a location with a tariff window
    nonce = at.session_state["loc_draft_nonce"]
    at.text_input(key=f"loc_{nonce}_name").set_value("Cabin")
    at.number_input(key=f"loc_{nonce}_lat").set_value(59.33)
    at.number_input(key=f"loc_{nonce}_lon").set_value(18.06)
    at.number_input(key=f"loc_{nonce}_radius").set_value(200.0)
    at.number_input(key=f"loc_{nonce}_price").set_value(0.30)
    at.number_input(key=f"loc_{nonce}_fee").set_value(0.50)
    at.button(key="loc_add_tariff").click().run()
    assert not at.exception

    nonce = at.session_state["loc_draft_nonce"]
    at.text_input(key=f"loc_{nonce}_t_from_0").set_value("22:00")
    at.text_input(key=f"loc_{nonce}_t_to_0").set_value("06:00")
    at.number_input(key=f"loc_{nonce}_t_price_0").set_value(0.12)
    at.multiselect(key=f"loc_{nonce}_t_days_0").set_value(["sat", "sun"])
    at.button(key="loc_save_btn").click().run()
    assert not at.exception

    cfg = config.load()
    cabin = next(loc for loc in cfg["locations"] if loc["name"] == "Cabin")
    assert cabin["lat"] == 59.33
    assert cabin["lon"] == 18.06
    assert cabin["radius_m"] == 200
    assert cabin["price_per_kwh"] == 0.30
    assert cabin["session_fee"] == 0.50
    assert cabin["tariff"] == [{"from": "22:00", "to": "06:00", "price_per_kwh": 0.12, "days": ["sat", "sun"]}]

    # Verify derive.price_sessions prices a weekend overnight session using the UI location & tariff
    start = pd.Timestamp("2026-12-19 23:00", tz=cfg["timezone"])  # Saturday night
    end = pd.Timestamp("2026-12-20 01:00", tz=cfg["timezone"])  # Sunday early morning
    sessions = pd.DataFrame([{"start": start, "end": end, "kwh_from_power": 10.0, "partial": False}])
    loc_df = pd.DataFrame(
        [
            {
                "time": start - pd.Timedelta(minutes=5),
                "coordinate.latitude": 59.33,
                "coordinate.longitude": 18.06,
            }
        ]
    )
    batt_df = pd.DataFrame(
        [
            {"time": start, "chargingPowerWatts": 5000.0},
            {"time": end, "chargingPowerWatts": 5000.0},
        ]
    )
    priced = derive.price_sessions(sessions, loc_df, cfg, batt_df)
    assert priced.iloc[0]["location"] == "Cabin"
    assert priced.iloc[0]["cost"] == pytest.approx(10.0 * 0.12 + 0.50, abs=0.01)

    # Edit Cabin base price
    cabin_idx = next(i for i, loc in enumerate(cfg["locations"]) if loc["name"] == "Cabin")
    at.button(key=f"loc_edit_{cabin_idx}").click().run()
    assert not at.exception
    nonce = at.session_state["loc_draft_nonce"]
    at.number_input(key=f"loc_{nonce}_price").set_value(0.35)
    at.button(key="loc_save_btn").click().run()
    assert not at.exception
    assert next(loc for loc in config.load()["locations"] if loc["name"] == "Cabin")["price_per_kwh"] == 0.35

    # Delete Cabin
    cabin_idx = next(i for i, loc in enumerate(config.load()["locations"]) if loc["name"] == "Cabin")
    at.button(key=f"loc_del_{cabin_idx}").click().run()
    assert not at.exception
    assert not any(loc["name"] == "Cabin" for loc in config.load()["locations"])

    # Reset locations & default price back to env/config defaults
    at.button(key="reset_locations_default").click().run()
    assert not at.exception
    next(b for b in at.button if b.label == "Reset default price").click().run()
    assert not at.exception
    with collect.connect(demo_db) as db:
        ov = settings.load_overrides(db)
    assert "locations" not in ov and "pricing.default_price_per_kwh" not in ov
