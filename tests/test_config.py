import pytest

from polestar import config


def test_defaults_without_file(tmp_path):
    cfg = config.load(tmp_path / "missing.toml")
    assert cfg["interval"] == 300 and cfg["interval_active"] == 60 and cfg["locations"] == []


def test_load_and_nearest_match(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("""
[poll]
interval = 120
[[location]]
name = "A"
lat = 50.0
lon = 3.0
price_per_kwh = 0.1
""")
    cfg = config.load(p)
    assert cfg["interval"] == 120 and cfg["interval_active"] == 60
    assert config.match_location(cfg, 50.0005, 3.0) == ("A", 0.1)   # ~55 m
    assert config.match_location(cfg, 50.01, 3.0) == (None, None)    # ~1.1 km


def test_service_status(tmp_path):
    cfg = config.load(tmp_path / "missing.toml")
    assert config.service_status(cfg, 507, 23803) == "ok"
    assert config.service_status(cfg, 20, 23803) == "soon"
    assert config.service_status(cfg, 507, 1200) == "soon"
    assert config.service_status(cfg, 0, 5000) == "overdue"


def test_air_status_uses_the_configured_limits(tmp_path):
    cfg = config.load(str(tmp_path / "none.toml"))
    assert [config.air_status(cfg, v) for v in (0, 5, 6, 15, 16, None, float("nan"))] == ["good", "good", "moderate", "moderate", "high", None, None]
    (tmp_path / "c.toml").write_text("[air]\ngood = 10\n")
    assert config.air_status(config.load(str(tmp_path / "c.toml")), 8) == "good"


def test_env_overrides_all_scalar_settings_without_file(tmp_path, monkeypatch):
    env = {
        "TZ": "Europe/Berlin",
        "POLL_INTERVAL": "120",
        "POLL_INTERVAL_ACTIVE": "30",
        "REPORT_ENABLED": "false",
        "REPORT_PROVIDER": "openai",
        "REPORT_MODEL": "gpt-6.2-sol",
        "REPORT_BASE_URL": "https://proxy.example/v1",
        "DEFAULT_PRICE_PER_KWH": "0.31",
        "CO2_G_PER_KWH": "45.5",
        "SERVICE_WARN_DAYS": "14",
        "SERVICE_WARN_KM": "800",
        "STALE_HOURS": "4.5",
        "AIR_GOOD": "4",
        "AIR_MODERATE": "12.5",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("POLESTAR_TIMEZONE", raising=False)

    cfg = config.load(tmp_path / "missing.toml")
    assert cfg["timezone"] == "Europe/Berlin"
    assert cfg["report"]["timezone"] == "Europe/Berlin"
    assert cfg["interval"] == 120
    assert cfg["interval_active"] == 30
    assert cfg["report"]["enabled"] is False
    assert cfg["report"]["provider"] == "openai"
    assert cfg["report"]["model"] == "gpt-6.2-sol"
    assert cfg["report"]["base_url"] == "https://proxy.example/v1"
    assert cfg["default_price"] == 0.31
    assert cfg["co2_g_per_kwh"] == 45.5
    assert cfg["service"] == {"warn_days": 14, "warn_km": 800}
    assert cfg["alerts"] == {"stale_hours": 4.5}
    assert cfg["air"] == {"good": 4, "moderate": 12.5}


def test_timezone_precedence_and_tz_colon_prefix(tmp_path, monkeypatch):
    p = tmp_path / "c.toml"
    p.write_text('timezone = "Europe/Stockholm"\n')
    monkeypatch.delenv("POLESTAR_TIMEZONE", raising=False)
    monkeypatch.setenv("TZ", ":UTC")

    assert config.load(tmp_path / "missing.toml")["timezone"] == "UTC"
    assert config.load(p)["timezone"] == "Europe/Stockholm"

    monkeypatch.setenv("POLESTAR_TIMEZONE", "America/New_York")
    assert config.load(p)["timezone"] == "America/New_York"


def test_empty_env_vars_fall_back_to_file_and_defaults(tmp_path, monkeypatch):
    p = tmp_path / "c.toml"
    p.write_text('[poll]\ninterval = 90\n[report]\nenabled = false\n[alerts]\nstale_hours = 3\n')
    for k in (
        "POLESTAR_TIMEZONE", "TZ", "POLL_INTERVAL", "POLL_INTERVAL_ACTIVE", "REPORT_ENABLED",
        "REPORT_PROVIDER", "REPORT_MODEL", "REPORT_BASE_URL", "DEFAULT_PRICE_PER_KWH", "CO2_G_PER_KWH",
        "SERVICE_WARN_DAYS", "SERVICE_WARN_KM", "STALE_HOURS", "AIR_GOOD", "AIR_MODERATE",
    ):
        monkeypatch.setenv(k, "")

    cfg = config.load(p)
    assert cfg["timezone"] == "Europe/Paris"
    assert cfg["interval"] == 90
    assert cfg["report"]["enabled"] is False
    assert cfg["alerts"]["stale_hours"] == 3


def test_report_enabled_bool_parsing_and_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("REPORT_ENABLED", "true")
    assert config.load(tmp_path / "missing.toml")["report"]["enabled"] is True

    monkeypatch.setenv("REPORT_ENABLED", "0")
    assert config.load(tmp_path / "missing.toml")["report"]["enabled"] is False

    monkeypatch.setenv("REPORT_ENABLED", "maybe")
    with pytest.raises(ValueError, match="REPORT_ENABLED"):
        config.load(tmp_path / "missing.toml")


def test_parse_schedule_and_env_override(tmp_path, monkeypatch):
    assert config.parse_schedule("08:15") == "08:15"
    assert config.parse_schedule("8:05") == "08:05"
    assert config.parse_schedule(" 23:59 ") == "23:59"
    for off in (None, False, "", "off", "FALSE", "0", "no", "none", "disabled"):
        assert config.parse_schedule(off) is None
    for bad in ("25:00", "12:60", "8:5", "bogus", "08:15:00", True, 815):
        with pytest.raises(ValueError, match="invalid report schedule"):
            config.parse_schedule(bad)

    monkeypatch.delenv("REPORT_SCHEDULE", raising=False)
    assert config.load(tmp_path / "missing.toml")["report"]["schedule"] == "08:15"

    p = tmp_path / "c.toml"
    p.write_text('[report]\nschedule = "off"\n')
    assert config.load(p)["report"]["schedule"] is None

    monkeypatch.setenv("REPORT_SCHEDULE", "")
    assert config.load(p)["report"]["schedule"] is None
    assert config.load(tmp_path / "missing.toml")["report"]["schedule"] == "08:15"

    monkeypatch.setenv("REPORT_SCHEDULE", "9:30")
    assert config.load(p)["report"]["schedule"] == "09:30"
