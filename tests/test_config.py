import json
from pathlib import Path

import pytest

from polestar import config

ALL_ENV_VARS = (
    "DB_PATH",
    "TIMEZONE",
    "TZ",
    "BATTERY_KWH",
    "LOCATIONS",
    "POLESTAR_APP_ID",
    "POLESTAR_SECRET",
    "POLESTAR_ACCOUNT_ID",
    "POLESTAR_M2M_ENDPOINT",
    "POLESTAR_VIN",
    "POLL_INTERVAL",
    "POLL_INTERVAL_ACTIVE",
    "SERVICE_WARN_DAYS",
    "SERVICE_WARN_KM",
    "ALERTS_STALE_HOURS",
    "ALERTS_HEARTBEAT_URL",
    "ALERTS_NOTIFY_URL",
    "BACKUP_DIR",
    "BACKUP_KEEP",
    "BACKUP_INTERVAL_HOURS",
    "AUTH_ADMINS",
    "AUTH_REDIRECT_URI",
    "AUTH_COOKIE_SECRET",
    "AUTH_CLIENT_ID",
    "AUTH_CLIENT_SECRET",
    "AUTH_SERVER_METADATA_URL",
    "CO2_G_PER_KWH",
    "AIR_GOOD",
    "AIR_MODERATE",
    "REPORT_ENABLED",
    "REPORT_PROVIDER",
    "REPORT_MODEL",
    "REPORT_BASE_URL",
    "REPORT_ANTHROPIC_API_KEY",
    "REPORT_OPENAI_API_KEY",
    "REPORT_GEMINI_API_KEY",
    "REPORT_MISTRAL_API_KEY",
    "REPORT_XAI_API_KEY",
    "PRICING_DEFAULT_PRICE_PER_KWH",
    "CARSTATSVIEWER_USERNAME",
    "CARSTATSVIEWER_PASSWORD",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ALL_ENV_VARS:
        monkeypatch.delenv(key, raising=False)


def test_defaults_without_file(tmp_path: Path) -> None:
    cfg = config.load(tmp_path / "missing.toml")
    assert cfg == {
        "db_path": "data/telemetry.db",
        "battery_kwh": 78.0,
        "vin": None,
        "polestar": {
            "app_id": None,
            "secret": None,
            "account_id": None,
            "m2m_endpoint": config.DEFAULT_M2M_ENDPOINT,
            "vin": None,
        },
        "timezone": "Europe/Paris",
        "interval": 300,
        "interval_active": 60,
        "report": {
            "enabled": True,
            "provider": None,
            "model": None,
            "base_url": None,
            "anthropic_api_key": None,
            "openai_api_key": None,
            "gemini_api_key": None,
            "mistral_api_key": None,
            "xai_api_key": None,
            "timezone": "Europe/Paris",
        },
        "co2_g_per_kwh": None,
        "service": {"warn_days": 30, "warn_km": 1500},
        "alerts": {"stale_hours": 6, "heartbeat_url": None, "notify_url": None},
        "backup": {"dir": None, "keep": 14, "interval_hours": 24},
        "auth": {
            "admins": [],
            "redirect_uri": None,
            "cookie_secret": None,
            "client_id": None,
            "client_secret": None,
            "server_metadata_url": None,
        },
        "air": {"good": 5, "moderate": 15},
        "carstatsviewer": {"username": None, "password": None},
        "default_price": None,
        "locations": [],
    }
    assert isinstance(cfg["battery_kwh"], float)


def test_load_and_nearest_match(tmp_path: Path) -> None:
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
    assert config.match_location(cfg, 50.0005, 3.0) == ("A", 0.1)  # ~55 m
    assert config.match_location(cfg, 50.01, 3.0) == (None, None)  # ~1.1 km


def test_service_status(tmp_path: Path) -> None:
    cfg = config.load(tmp_path / "missing.toml")
    assert config.service_status(cfg, 507, 23803) == "ok"
    assert config.service_status(cfg, 20, 23803) == "soon"
    assert config.service_status(cfg, 507, 1200) == "soon"
    assert config.service_status(cfg, 0, 5000) == "overdue"


def test_air_status_uses_the_configured_limits(tmp_path: Path) -> None:
    cfg = config.load(str(tmp_path / "none.toml"))
    assert [config.air_status(cfg, v) for v in (0, 5, 6, 15, 16, None, float("nan"))] == [
        "good",
        "good",
        "moderate",
        "moderate",
        "high",
        None,
        None,
    ]
    (tmp_path / "c.toml").write_text("[air]\ngood = 10\n")
    assert config.air_status(config.load(str(tmp_path / "c.toml")), 8) == "good"


def test_toml_overrides_defaults_and_env_overrides_toml_for_every_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "full.toml"
    p.write_text("""
db_path = "custom/from-toml.db"
timezone = "Europe/Stockholm"
battery_kwh = 69

[polestar]
app_id = "toml-app"
secret = "toml-secret"
account_id = "toml-acct"
m2m_endpoint = "https://toml.example/m2m"
vin = "TOMLVIN0000000001"

[poll]
interval = 240
interval_active = 45

[service]
warn_days = 20
warn_km = 1000

[alerts]
stale_hours = 8
heartbeat_url = "https://hc-toml.example/1"
notify_url = "https://ntfy-toml.example/1"

[backup]
dir = "/toml/backups"
keep = 7
interval_hours = 12

[auth]
admins = ["toml-admin@example.com"]
redirect_uri = "https://toml.example/oauth2callback"
cookie_secret = "toml-cookie"
client_id = "toml-client"
client_secret = "toml-client-secret"
server_metadata_url = "https://idp-toml.example/.well-known/openid-configuration"

[co2]
g_per_kwh = 120

[air]
good = 6
moderate = 18

[report]
enabled = false
provider = "anthropic"
model = "toml-model"
base_url = "https://toml-llm.example/v1"
anthropic_api_key = "toml-ant"
openai_api_key = "toml-oai"
gemini_api_key = "toml-gem"
mistral_api_key = "toml-mis"
xai_api_key = "toml-xai"

[pricing]
default_price_per_kwh = 0.29

[[location]]
name = "TOML Home"
lat = 50.0
lon = 3.0
price_per_kwh = 0.15
""")
    cfg_toml = config.load(p)
    assert cfg_toml["db_path"] == "custom/from-toml.db"
    assert cfg_toml["timezone"] == "Europe/Stockholm"
    assert cfg_toml["report"]["timezone"] == "Europe/Stockholm"
    assert cfg_toml["battery_kwh"] == 69.0 and isinstance(cfg_toml["battery_kwh"], float)
    assert cfg_toml["vin"] == "TOMLVIN0000000001"
    assert cfg_toml["polestar"] == {
        "app_id": "toml-app",
        "secret": "toml-secret",
        "account_id": "toml-acct",
        "m2m_endpoint": "https://toml.example/m2m",
        "vin": "TOMLVIN0000000001",
    }
    assert cfg_toml["interval"] == 240
    assert cfg_toml["interval_active"] == 45
    assert cfg_toml["service"] == {"warn_days": 20, "warn_km": 1000}
    assert cfg_toml["alerts"] == {
        "stale_hours": 8,
        "heartbeat_url": "https://hc-toml.example/1",
        "notify_url": "https://ntfy-toml.example/1",
    }
    assert cfg_toml["backup"] == {"dir": "/toml/backups", "keep": 7, "interval_hours": 12}
    assert cfg_toml["auth"] == {
        "admins": ["toml-admin@example.com"],
        "redirect_uri": "https://toml.example/oauth2callback",
        "cookie_secret": "toml-cookie",
        "client_id": "toml-client",
        "client_secret": "toml-client-secret",
        "server_metadata_url": "https://idp-toml.example/.well-known/openid-configuration",
    }
    assert cfg_toml["co2_g_per_kwh"] == 120.0
    assert cfg_toml["air"] == {"good": 6, "moderate": 18}
    assert cfg_toml["report"] == {
        "enabled": False,
        "provider": "anthropic",
        "model": "toml-model",
        "base_url": "https://toml-llm.example/v1",
        "anthropic_api_key": "toml-ant",
        "openai_api_key": "toml-oai",
        "gemini_api_key": "toml-gem",
        "mistral_api_key": "toml-mis",
        "xai_api_key": "toml-xai",
        "timezone": "Europe/Stockholm",
    }
    assert cfg_toml["default_price"] == 0.29
    assert cfg_toml["locations"] == [
        {
            "radius_m": 150,
            "name": "TOML Home",
            "lat": 50.0,
            "lon": 3.0,
            "price_per_kwh": 0.15,
        }
    ]

    env_locs = [
        {
            "name": "ENV Charger",
            "lat": 51.0,
            "lon": 4.0,
            "price_per_kwh": 0.42,
            "session_fee": 1.5,
            "tariff": [{"from": "22:00", "to": "06:00", "price_per_kwh": 0.25}],
        }
    ]
    env = {
        "DB_PATH": "custom/from-env.db",
        "TIMEZONE": "Europe/Berlin",
        "BATTERY_KWH": "82",
        "LOCATIONS": json.dumps(env_locs),
        "POLESTAR_APP_ID": "env-app",
        "POLESTAR_SECRET": "env-secret",
        "POLESTAR_ACCOUNT_ID": "env-acct",
        "POLESTAR_M2M_ENDPOINT": "https://env.example/m2m",
        "POLESTAR_VIN": "ENVVIN00000000002",
        "POLL_INTERVAL": "120",
        "POLL_INTERVAL_ACTIVE": "30",
        "SERVICE_WARN_DAYS": "14",
        "SERVICE_WARN_KM": "800",
        "ALERTS_STALE_HOURS": "4.5",
        "ALERTS_HEARTBEAT_URL": "https://hc-env.example/2",
        "ALERTS_NOTIFY_URL": "https://ntfy-env.example/2",
        "BACKUP_DIR": "/env/backups",
        "BACKUP_KEEP": "21",
        "BACKUP_INTERVAL_HOURS": "6.5",
        "AUTH_ADMINS": "Env@Example.com, ops@example.com",
        "AUTH_REDIRECT_URI": "https://env.example/oauth2callback",
        "AUTH_COOKIE_SECRET": "env-cookie",
        "AUTH_CLIENT_ID": "env-client",
        "AUTH_CLIENT_SECRET": "env-client-secret",
        "AUTH_SERVER_METADATA_URL": "https://idp-env.example/.well-known/openid-configuration",
        "CO2_G_PER_KWH": "45.5",
        "AIR_GOOD": "4",
        "AIR_MODERATE": "12.5",
        "REPORT_ENABLED": "true",
        "REPORT_PROVIDER": "openai",
        "REPORT_MODEL": "gpt-6.2-sol",
        "REPORT_BASE_URL": "https://proxy.example/v1",
        "REPORT_ANTHROPIC_API_KEY": "env-ant",
        "REPORT_OPENAI_API_KEY": "env-oai",
        "REPORT_GEMINI_API_KEY": "env-gem",
        "REPORT_MISTRAL_API_KEY": "env-mis",
        "REPORT_XAI_API_KEY": "env-xai",
        "PRICING_DEFAULT_PRICE_PER_KWH": "0.31",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    cfg = config.load(p)
    assert cfg["db_path"] == "custom/from-env.db"
    assert cfg["timezone"] == "Europe/Berlin"
    assert cfg["report"]["timezone"] == "Europe/Berlin"
    assert cfg["battery_kwh"] == 82.0 and isinstance(cfg["battery_kwh"], float)
    assert cfg["vin"] == "ENVVIN00000000002"
    assert cfg["polestar"] == {
        "app_id": "env-app",
        "secret": "env-secret",
        "account_id": "env-acct",
        "m2m_endpoint": "https://env.example/m2m",
        "vin": "ENVVIN00000000002",
    }
    assert cfg["interval"] == 120
    assert cfg["interval_active"] == 30
    assert cfg["service"] == {"warn_days": 14, "warn_km": 800}
    assert cfg["alerts"] == {
        "stale_hours": 4.5,
        "heartbeat_url": "https://hc-env.example/2",
        "notify_url": "https://ntfy-env.example/2",
    }
    assert cfg["backup"] == {"dir": "/env/backups", "keep": 21, "interval_hours": 6.5}
    assert cfg["auth"] == {
        "admins": ["env@example.com", "ops@example.com"],
        "redirect_uri": "https://env.example/oauth2callback",
        "cookie_secret": "env-cookie",
        "client_id": "env-client",
        "client_secret": "env-client-secret",
        "server_metadata_url": "https://idp-env.example/.well-known/openid-configuration",
    }
    assert cfg["co2_g_per_kwh"] == 45.5
    assert cfg["air"] == {"good": 4, "moderate": 12.5}
    assert cfg["report"] == {
        "enabled": True,
        "provider": "openai",
        "model": "gpt-6.2-sol",
        "base_url": "https://proxy.example/v1",
        "anthropic_api_key": "env-ant",
        "openai_api_key": "env-oai",
        "gemini_api_key": "env-gem",
        "mistral_api_key": "env-mis",
        "xai_api_key": "env-xai",
        "timezone": "Europe/Berlin",
    }
    assert cfg["default_price"] == 0.31
    assert cfg["locations"] == [{"radius_m": 150, **env_locs[0]}]


def test_timezone_precedence_and_tz_colon_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "c.toml"
    p.write_text('timezone = "Europe/Stockholm"\n')
    monkeypatch.setenv("TZ", ":UTC")

    assert config.load(tmp_path / "missing.toml")["timezone"] == "UTC"
    assert config.load(p)["timezone"] == "Europe/Stockholm"

    monkeypatch.setenv("TIMEZONE", "America/New_York")
    assert config.load(p)["timezone"] == "America/New_York"


def test_empty_env_vars_and_empty_toml_strings_fall_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "c.toml"
    p.write_text("""
[polestar]
app_id = "  "
m2m_endpoint = ""
vin = "   "
[poll]
interval = 90
[report]
enabled = false
anthropic_api_key = ""
[alerts]
stale_hours = 3
heartbeat_url = "   "
[auth]
client_secret = ""
""")
    for k in ALL_ENV_VARS:
        monkeypatch.setenv(k, "   ")

    cfg = config.load(p)
    assert cfg["timezone"] == "Europe/Paris"
    assert cfg["db_path"] == "data/telemetry.db"
    assert cfg["battery_kwh"] == 78.0
    assert cfg["polestar"]["app_id"] is None
    assert cfg["polestar"]["m2m_endpoint"] == config.DEFAULT_M2M_ENDPOINT
    assert cfg["polestar"]["vin"] is None
    assert cfg["interval"] == 90
    assert cfg["report"]["enabled"] is False
    assert cfg["report"]["anthropic_api_key"] is None
    assert cfg["alerts"]["stale_hours"] == 3
    assert cfg["alerts"]["heartbeat_url"] is None
    assert cfg["auth"]["client_secret"] is None


def test_falsy_values_override_toml_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "c.toml"
    p.write_text("""
battery_kwh = 80
[backup]
keep = 14
[co2]
g_per_kwh = 60
[pricing]
default_price_per_kwh = 0.25
[report]
enabled = true
[[location]]
name = "Home"
lat = 50.0
lon = 3.0
price_per_kwh = 0.1
""")
    monkeypatch.setenv("BACKUP_KEEP", "0")
    monkeypatch.setenv("CO2_G_PER_KWH", "0")
    monkeypatch.setenv("PRICING_DEFAULT_PRICE_PER_KWH", "0")
    monkeypatch.setenv("REPORT_ENABLED", "false")
    monkeypatch.setenv("LOCATIONS", "[]")
    cfg = config.load(p)
    assert cfg["backup"]["keep"] == 0
    assert cfg["co2_g_per_kwh"] == 0.0
    assert cfg["default_price"] == 0.0
    assert cfg["report"]["enabled"] is False
    assert cfg["locations"] == []


def test_locations_env_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCATIONS", "{bad json")
    with pytest.raises(ValueError, match="invalid JSON for LOCATIONS"):
        config.load(tmp_path / "missing.toml")

    for bad in ('{"name": "A"}', '["not-a-dict"]'):
        monkeypatch.setenv("LOCATIONS", bad)
        with pytest.raises(ValueError, match="JSON array of location objects"):
            config.load(tmp_path / "missing.toml")


def test_report_enabled_bool_parsing_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPORT_ENABLED", "true")
    assert config.load(tmp_path / "missing.toml")["report"]["enabled"] is True

    monkeypatch.setenv("REPORT_ENABLED", "0")
    assert config.load(tmp_path / "missing.toml")["report"]["enabled"] is False

    monkeypatch.setenv("REPORT_ENABLED", "maybe")
    with pytest.raises(ValueError, match="REPORT_ENABLED"):
        config.load(tmp_path / "missing.toml")


def test_auth_admins_parsing_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "c.toml"
    p.write_text('[auth]\nadmins = [" Alice@Example.com ", "bob@example.com", "alice@example.com", ""]\n')
    assert config.load(p)["auth"]["admins"] == ["alice@example.com", "bob@example.com"]

    monkeypatch.setenv("AUTH_ADMINS", "  ")
    assert config.load(p)["auth"]["admins"] == ["alice@example.com", "bob@example.com"]

    monkeypatch.setenv("AUTH_ADMINS", "Root@Example.com, ops@example.com, root@example.com, ")
    assert config.load(p)["auth"]["admins"] == ["root@example.com", "ops@example.com"]
    assert config.load(tmp_path / "missing.toml")["auth"]["admins"] == ["root@example.com", "ops@example.com"]
