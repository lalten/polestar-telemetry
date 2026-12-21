import sqlite3
from pathlib import Path

import httpx
import pytest

from polestar import client as client_mod
from polestar import collect, config, settings


@pytest.fixture
def env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    cfg_path = tmp_path / "config.toml"
    db_path = str(tmp_path / "telemetry.db")
    monkeypatch.setenv("CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(collect, "DB_PATH", db_path)
    monkeypatch.setattr(client_mod, "load_dotenv", lambda: None)
    for var in (
        "TIMEZONE",
        "TZ",
        "BATTERY_KWH",
        "POLL_INTERVAL",
        "POLL_INTERVAL_ACTIVE",
        "POLESTAR_APP_ID",
        "POLESTAR_SECRET",
        "POLESTAR_ACCOUNT_ID",
        "POLESTAR_M2M_ENDPOINT",
        "POLESTAR_VIN",
        "CO2_G_PER_KWH",
        "PRICING_DEFAULT_PRICE_PER_KWH",
        "LOCATIONS",
        "REPORT_ENABLED",
        "REPORT_PROVIDER",
        "ALERTS_NOTIFY_URL",
        "DB_PATH",
        "BACKUP_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    return cfg_path, db_path


def test_precedence_ui_beats_env_beats_toml_beats_default(
    env_setup: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, db_path = env_setup
    cfg_path.write_text('timezone = "Europe/Berlin"\nbattery_kwh = 75.0\n[poll]\ninterval = 200\n')
    monkeypatch.setenv("BATTERY_KWH", "80.0")
    monkeypatch.setenv("POLL_INTERVAL", "180")

    # Without DB overrides: env > toml > default
    base = config.load_base()
    assert base["timezone"] == "Europe/Berlin"
    assert base["battery_kwh"] == 80.0
    assert base["interval"] == 180
    assert base["interval_active"] == 60
    assert config.load() == base

    # With DB overrides: UI > env > toml > default
    with collect.connect(db_path) as db:
        settings.set_many(
            db,
            {
                "timezone": "America/New_York",
                "battery_kwh": 82.5,
                "poll.interval": 120,
                "polestar.vin": "YSMYKEAE1PB000001",
                "co2.g_per_kwh": 42.0,
                "pricing.default_price_per_kwh": 0.35,
            },
        )

    eff = config.load()
    assert eff["timezone"] == "America/New_York"
    assert eff["report"]["timezone"] == "America/New_York"
    assert eff["battery_kwh"] == 82.5
    assert eff["interval"] == 120
    assert eff["vin"] == "YSMYKEAE1PB000001"
    assert eff["polestar"]["vin"] == "YSMYKEAE1PB000001"
    assert eff["co2_g_per_kwh"] == 42.0
    assert eff["default_price"] == 0.35

    # load_base ignores DB overrides
    base2 = config.load_base()
    assert base2["battery_kwh"] == 80.0
    assert base2["interval"] == 180
    assert base2["timezone"] == "Europe/Berlin"

    # Clearing falls back to env / toml / default
    with collect.connect(db_path) as db:
        settings.clear_many(db, ["battery_kwh", "timezone", "poll.interval"])
    after = config.load()
    assert after["battery_kwh"] == 80.0
    assert after["timezone"] == "Europe/Berlin"
    assert after["interval"] == 180
    assert after["vin"] == "YSMYKEAE1PB000001"


def test_missing_db_or_missing_table_returns_empty(tmp_path: Path) -> None:
    assert settings.load_overrides_from_path(str(tmp_path / "nope.db")) == {}
    legacy_db = tmp_path / "legacy.db"
    with sqlite3.connect(legacy_db) as db:
        db.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
    assert settings.load_overrides_from_path(str(legacy_db)) == {}


def test_null_override_clears_env_value(env_setup: tuple[Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    _, db_path = env_setup
    monkeypatch.setenv("CO2_G_PER_KWH", "120")
    monkeypatch.setenv("PRICING_DEFAULT_PRICE_PER_KWH", "0.40")
    with collect.connect(db_path) as db:
        settings.set_many(db, {"co2.g_per_kwh": None, "pricing.default_price_per_kwh": None})
    eff = config.load()
    assert eff["co2_g_per_kwh"] is None
    assert eff["default_price"] is None


def test_rejects_bootstrap_and_unknown_keys(env_setup: tuple[Path, str]) -> None:
    _, db_path = env_setup
    with collect.connect(db_path) as db:
        for bad_key in ("db_path", "backup.dir", "auth.admins", "auth.client_secret", "nope"):
            with pytest.raises(ValueError, match="Unknown or non-UI-editable"):
                settings.set_many(db, {bad_key: "x"})
            with pytest.raises(ValueError, match="Unknown or non-UI-editable"):
                settings.clear_many(db, [bad_key])


def test_validation_rules(env_setup: tuple[Path, str]) -> None:
    _, db_path = env_setup
    with collect.connect(db_path) as db:
        with pytest.raises(ValueError):
            settings.set_many(db, {"timezone": "Mars/Olympus"})
        with pytest.raises(ValueError):
            settings.set_many(db, {"battery_kwh": 20.0})
        with pytest.raises(ValueError):
            settings.set_many(db, {"poll.interval": 5})
        with pytest.raises(ValueError):
            settings.set_many(db, {"poll.interval": True})
        with pytest.raises(ValueError):
            settings.set_many(db, {"alerts.notify_url": "ftp://example.com"})
        with pytest.raises(ValueError):
            settings.set_many(db, {"report.provider": "unknown-llm"})
        with pytest.raises(ValueError):
            settings.set_many(db, {"report.enabled": "yes"})
        with pytest.raises(ValueError):
            settings.set_many(db, {"polestar.vin": "BAD VIN"})

        # Valid locations & tariffs get normalized
        saved = settings.set_many(
            db,
            {
                "locations": [
                    {
                        "name": " Home ",
                        "lat": 50.0,
                        "lon": 3.0,
                        "price_per_kwh": 0.25,
                        "session_fee": 0.5,
                        "tariff": [
                            {"from": "23:00", "to": "07:00", "price_per_kwh": 0.15, "days": ["Sat", "sun", "sat"]}
                        ],
                    }
                ]
            },
        )
        loc = saved["locations"][0]
        assert loc["name"] == "Home"
        assert loc["radius_m"] == 150
        assert loc["tariff"][0]["days"] == ["sat", "sun"]

        # Invalid locations rejected
        with pytest.raises(ValueError, match="duplicate"):
            settings.set_many(
                db,
                {
                    "locations": [
                        {"name": "Home", "lat": 50.0, "lon": 3.0, "price_per_kwh": 0.2},
                        {"name": "home", "lat": 51.0, "lon": 4.0, "price_per_kwh": 0.3},
                    ]
                },
            )
        with pytest.raises(ValueError, match="HH:MM"):
            settings.set_many(
                db,
                {
                    "locations": [
                        {
                            "name": "Home",
                            "lat": 50.0,
                            "lon": 3.0,
                            "price_per_kwh": 0.2,
                            "tariff": [{"from": "25:00", "to": "07:00", "price_per_kwh": 0.1}],
                        }
                    ]
                },
            )
        with pytest.raises(ValueError, match="invalid day"):
            settings.set_many(
                db,
                {
                    "locations": [
                        {
                            "name": "Home",
                            "lat": 50.0,
                            "lon": 3.0,
                            "price_per_kwh": 0.2,
                            "tariff": [{"from": "00:00", "to": "06:00", "price_per_kwh": 0.1, "days": ["funday"]}],
                        }
                    ]
                },
            )


def test_set_many_is_atomic(env_setup: tuple[Path, str]) -> None:
    _, db_path = env_setup
    with collect.connect(db_path) as db:
        with pytest.raises(ValueError):
            settings.set_many(db, {"battery_kwh": 79.0, "poll.interval": 1})
        assert settings.load_overrides(db) == {}


def test_is_secret() -> None:
    assert settings.is_secret("polestar.secret") is True
    assert settings.is_secret("report.openai_api_key") is True
    assert settings.is_secret("alerts.notify_url") is True
    assert settings.is_secret("carstatsviewer.password") is True
    assert settings.is_secret("battery_kwh") is False
    assert settings.is_secret("polestar.m2m_endpoint") is False


def test_client_sync_config_and_unconfigured_loop(
    env_setup: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, db_path = env_setup
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"accessToken": f"tok{len(calls)}", "expiresIn": 3600})
        return httpx.Response(200, json={"data": ["VIN1"]})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    c = client_mod.PolestarClient(http=http, allow_unconfigured=True)
    assert not c.configured

    # Once mode fails loudly when unconfigured
    with collect.connect(db_path) as db, pytest.raises(ValueError, match="missing Polestar API credentials"):
        collect.run(c, db, once=True)

    # sync_config enables client and clears caches on change
    assert c.sync_config(
        {
            "app_id": "id1",
            "secret": "sec1",
            "account_id": None,
            "m2m_endpoint": "https://api.test/token",
        }
    )
    assert c.configured
    assert c.base == "https://api.test"
    assert c.account_id == "id1"
    c.vehicles()
    assert c._token is not None and c._vehicles is not None

    # Unchanged config does not invalidate caches
    assert not c.sync_config(
        {
            "app_id": "id1",
            "secret": "sec1",
            "account_id": None,
            "m2m_endpoint": "https://api.test/token",
        }
    )
    assert c._token is not None and c._vehicles is not None

    # Changed secret invalidates token and vehicles caches
    assert c.sync_config(
        {
            "app_id": "id1",
            "secret": "sec2",
            "account_id": "acc2",
            "m2m_endpoint": "https://api.test/token",
        }
    )
    assert c._token is None and c._vehicles is None
    assert c.account_id == "acc2"

    # Loop sleeps cleanly while unconfigured without hitting API
    monkeypatch.setattr(collect.time, "sleep", lambda _: (_ for _ in ()).throw(StopIteration))
    c_empty = client_mod.PolestarClient(http=http, allow_unconfigured=True)
    with collect.connect(db_path) as db, pytest.raises(StopIteration):
        collect.run(c_empty, db, once=False)
    assert "waiting for credentials" in capsys.readouterr().out
