"""Optional config.toml, environment variables, and UI overrides (UI > env > config.toml > defaults)."""

import datetime as dt
import json
import math
import os
import sqlite3
import sys
import tomllib
from typing import Any, Literal

from . import settings
from .settings import Location, Pricing, Tariff

Config = dict[str, Any]  # the nested settings dict built by load_base
ServiceStatus = Literal["ok", "soon", "overdue"]
AirStatus = Literal["good", "moderate", "high"]

DEFAULT_PATH = "config.toml"
DEFAULT_DB_PATH = "data/telemetry.db"
DEFAULT_BATTERY_KWH = 78.0
DEFAULT_RADIUS_M = 150
DEFAULT_M2M_ENDPOINT = "https://pc-api.polestar.com/eu-north-1/data-portal/m2m/token"

DEFAULTS = {"interval": 300, "interval_active": 60, "radius_m": DEFAULT_RADIUS_M}
POLESTAR_DEFAULTS = {
    "app_id": None,
    "secret": None,
    "account_id": None,
    "m2m_endpoint": DEFAULT_M2M_ENDPOINT,
    "vin": None,
}
REPORT_DEFAULTS = {
    "enabled": True,
    "timezone": "Europe/Paris",
    "provider": None,
    "model": None,
    "base_url": None,
    "anthropic_api_key": None,
    "openai_api_key": None,
    "gemini_api_key": None,
    "mistral_api_key": None,
    "xai_api_key": None,
}
SERVICE_DEFAULTS = {"warn_days": 30, "warn_km": 1500}
ALERT_DEFAULTS = {"stale_hours": 6, "heartbeat_url": None, "notify_url": None}
BACKUP_DEFAULTS = {"dir": None, "keep": 14, "interval_hours": 24}
AUTH_DEFAULTS = {
    "admins": [],
    "redirect_uri": None,
    "cookie_secret": None,
    "client_id": None,
    "client_secret": None,
    "server_metadata_url": None,
}
CARSTATSVIEWER_DEFAULTS = {"username": None, "password": None}  # webhook Basic Auth; unset = webhook off
AIR_DEFAULTS = {
    "good": 5,
    "moderate": 15,
}  # PM2.5 limits (assumed ug/m3), after the WHO 2021 annual and 24-hour guidelines


def _clean_str(value: object) -> str | None:
    if value is None:
        return None
    return str(value).strip() or None


def _env_str(name: str, default: object = None) -> str | None:
    v = os.environ.get(name, "").strip()
    return v or _clean_str(default)


def _env_int(name: str, default: Any) -> int:
    v = _env_str(name)
    return int(v) if v is not None else int(default)


def _env_float(name: str, default: Any) -> float | None:
    v = _env_str(name)
    if v is not None:
        return float(v)
    return float(default) if default is not None else None


def _env_num(name: str, default: Any) -> float:
    v = _env_str(name)
    if v is None:
        return default
    return float(v) if "." in v else int(v)


def _env_bool(name: str, default: Any) -> bool:
    v = _env_str(name)
    if v is None:
        return default
    low = v.lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid boolean for {name}: {v!r}")


def _env_locations(name: str, default: Any) -> list[Location]:
    v = _env_str(name)
    if v is not None:
        try:
            locs = json.loads(v)
        except json.JSONDecodeError as e:
            raise ValueError(f"invalid JSON for {name}: {e}") from e
        if not isinstance(locs, list) or not all(isinstance(item, dict) for item in locs):
            raise ValueError(f"{name} must be a JSON array of location objects")
    else:
        locs = default or []
    return [{"radius_m": DEFAULT_RADIUS_M, **loc} for loc in locs]


def _normalize_emails(values: Any) -> list[str]:
    if isinstance(values, str):
        values = values.split(",")
    out = []
    seen = set()
    for raw in values or ():
        email = str(raw).strip().lower()
        if email and email not in seen:
            seen.add(email)
            out.append(email)
    return out


def _env_emails(name: str, default: Any) -> list[str]:
    v = _env_str(name)
    if v is not None:
        return _normalize_emails(v.split(","))
    return _normalize_emails(default)


def load_base(path: str | os.PathLike[str] | None = None) -> Config:
    """Load configuration from env vars, config.toml, and built-in defaults (ignoring UI overrides)."""
    path = path or os.environ.get("CONFIG_PATH", DEFAULT_PATH)
    try:
        with open(path, "rb") as f:  # noqa: PTH123 -- Path("") is ".", an empty CONFIG_PATH must stay "missing"
            raw = tomllib.load(f)
    except FileNotFoundError:
        raw = {}
    polestar = {**POLESTAR_DEFAULTS, **raw.get("polestar", {})}
    poll = {**DEFAULTS, **raw.get("poll", {})}
    report = {**REPORT_DEFAULTS, **raw.get("report", {})}
    service = {**SERVICE_DEFAULTS, **raw.get("service", {})}
    alerts = {**ALERT_DEFAULTS, **raw.get("alerts", {})}
    backup = {**BACKUP_DEFAULTS, **raw.get("backup", {})}
    auth = {**AUTH_DEFAULTS, **raw.get("auth", {})}
    air = {**AIR_DEFAULTS, **raw.get("air", {})}
    csv = {**CARSTATSVIEWER_DEFAULTS, **raw.get("carstatsviewer", {})}
    ambient_tz = (_env_str("TZ") or "").lstrip(":") or None
    tz = _env_str("TIMEZONE") or _clean_str(raw.get("timezone")) or ambient_tz or REPORT_DEFAULTS["timezone"]
    polestar_cfg = {
        "app_id": _env_str("POLESTAR_APP_ID", polestar["app_id"]),
        "secret": _env_str("POLESTAR_SECRET", polestar["secret"]),
        "account_id": _env_str("POLESTAR_ACCOUNT_ID", polestar["account_id"]),
        "m2m_endpoint": _env_str("POLESTAR_M2M_ENDPOINT", polestar["m2m_endpoint"]) or DEFAULT_M2M_ENDPOINT,
        "vin": _env_str("POLESTAR_VIN", polestar["vin"]),
    }
    raw_battery = raw.get("battery_kwh")
    battery_kwh = _env_float("BATTERY_KWH", raw_battery if raw_battery is not None else DEFAULT_BATTERY_KWH)
    return {
        "db_path": _env_str("DB_PATH", raw.get("db_path")) or DEFAULT_DB_PATH,
        "battery_kwh": battery_kwh,
        "vin": polestar_cfg["vin"],
        "polestar": polestar_cfg,
        "timezone": tz,
        "interval": _env_int("POLL_INTERVAL", poll["interval"]),
        "interval_active": _env_int("POLL_INTERVAL_ACTIVE", poll["interval_active"]),
        "report": {
            "enabled": _env_bool("REPORT_ENABLED", report["enabled"]),
            "provider": _env_str("REPORT_PROVIDER", report["provider"]),
            "model": _env_str("REPORT_MODEL", report["model"]),
            "base_url": _env_str("REPORT_BASE_URL", report["base_url"]),
            "anthropic_api_key": _env_str("REPORT_ANTHROPIC_API_KEY", report["anthropic_api_key"]),
            "openai_api_key": _env_str("REPORT_OPENAI_API_KEY", report["openai_api_key"]),
            "gemini_api_key": _env_str("REPORT_GEMINI_API_KEY", report["gemini_api_key"]),
            "mistral_api_key": _env_str("REPORT_MISTRAL_API_KEY", report["mistral_api_key"]),
            "xai_api_key": _env_str("REPORT_XAI_API_KEY", report["xai_api_key"]),
            "timezone": tz,
        },
        "co2_g_per_kwh": _env_float("CO2_G_PER_KWH", raw.get("co2", {}).get("g_per_kwh")),
        "service": {
            "warn_days": _env_int("SERVICE_WARN_DAYS", service["warn_days"]),
            "warn_km": _env_int("SERVICE_WARN_KM", service["warn_km"]),
        },
        "alerts": {
            "stale_hours": _env_num("ALERTS_STALE_HOURS", alerts["stale_hours"]),
            "heartbeat_url": _env_str("ALERTS_HEARTBEAT_URL", alerts["heartbeat_url"]),
            "notify_url": _env_str("ALERTS_NOTIFY_URL", alerts["notify_url"]),
        },
        "backup": {
            "dir": _env_str("BACKUP_DIR", backup["dir"]),
            "keep": _env_int("BACKUP_KEEP", backup["keep"]),
            "interval_hours": _env_num("BACKUP_INTERVAL_HOURS", backup["interval_hours"]),
        },
        "auth": {
            "admins": _env_emails("AUTH_ADMINS", auth["admins"]),
            "redirect_uri": _env_str("AUTH_REDIRECT_URI", auth["redirect_uri"]),
            "cookie_secret": _env_str("AUTH_COOKIE_SECRET", auth["cookie_secret"]),
            "client_id": _env_str("AUTH_CLIENT_ID", auth["client_id"]),
            "client_secret": _env_str("AUTH_CLIENT_SECRET", auth["client_secret"]),
            "server_metadata_url": _env_str("AUTH_SERVER_METADATA_URL", auth["server_metadata_url"]),
        },
        "air": {
            "good": _env_num("AIR_GOOD", air["good"]),
            "moderate": _env_num("AIR_MODERATE", air["moderate"]),
        },
        "carstatsviewer": {
            "username": _env_str("CARSTATSVIEWER_USERNAME", csv["username"]),
            "password": _env_str("CARSTATSVIEWER_PASSWORD", csv["password"]),
        },
        "default_price": _env_float(
            "PRICING_DEFAULT_PRICE_PER_KWH", raw.get("pricing", {}).get("default_price_per_kwh")
        ),
        "locations": _env_locations("LOCATIONS", raw.get("location", [])),
    }


def apply_overrides(cfg: Config, overrides: dict[str, Any]) -> Config:
    """Apply SQLite UI setting overrides onto a base config dict (UI > env > config.toml > default)."""
    if not overrides:
        return cfg
    for key, val in overrides.items():
        if key == "timezone":
            if val:
                cfg["timezone"] = val
                cfg["report"]["timezone"] = val
        elif key == "battery_kwh":
            cfg["battery_kwh"] = float(val)
        elif key == "polestar.vin":
            cfg["polestar"]["vin"] = val
            cfg["vin"] = val
        elif key == "polestar.m2m_endpoint":
            cfg["polestar"]["m2m_endpoint"] = val or DEFAULT_M2M_ENDPOINT
        elif key.startswith("polestar."):
            cfg["polestar"][key.removeprefix("polestar.")] = val
        elif key == "poll.interval":
            cfg["interval"] = val
        elif key == "poll.interval_active":
            cfg["interval_active"] = val
        elif key.startswith("service."):
            cfg["service"][key.removeprefix("service.")] = val
        elif key.startswith("air."):
            cfg["air"][key.removeprefix("air.")] = val
        elif key == "co2.g_per_kwh":
            cfg["co2_g_per_kwh"] = float(val) if val is not None else None
        elif key.startswith("alerts."):
            cfg["alerts"][key.removeprefix("alerts.")] = val
        elif key.startswith("backup."):
            cfg["backup"][key.removeprefix("backup.")] = val
        elif key.startswith("report."):
            cfg["report"][key.removeprefix("report.")] = val
        elif key.startswith("carstatsviewer."):
            cfg["carstatsviewer"][key.removeprefix("carstatsviewer.")] = val
        elif key == "pricing.default_price_per_kwh":
            cfg["default_price"] = float(val) if val is not None else None
        elif key == "locations":
            cfg["locations"] = [{"radius_m": DEFAULT_RADIUS_M, **loc} for loc in val]
    cfg["vin"] = cfg["polestar"]["vin"]
    cfg["report"]["timezone"] = cfg["timezone"]
    return cfg


def load(path: str | os.PathLike[str] | None = None, db_path: str | os.PathLike[str] | None = None) -> Config:
    """Load effective configuration (UI overrides in SQLite > env > config.toml > defaults)."""
    cfg = load_base(path=path)
    collect_mod = sys.modules.get("polestar.collect")
    effective_db = db_path if db_path is not None else (getattr(collect_mod, "DB_PATH", None) or cfg["db_path"])
    overrides = settings.load_overrides_from_path(effective_db)
    return apply_overrides(cfg, overrides)


def resolve_vin(db: sqlite3.Connection, vin: str | None = None) -> str | None:
    """Explicit vin, else configured vin (`POLESTAR_VIN` / `[polestar] vin`), else the first VIN in `snapshots`."""
    v = vin or load()["vin"]
    if v:
        return v
    row = db.execute("SELECT vin FROM snapshots ORDER BY vin LIMIT 1").fetchone()
    return row[0] if row else None


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(a))


def match(cfg: Config, lat: float | None, lon: float | None) -> Location | None:
    """The nearest configured location whose radius contains the point, else None."""
    if lat is None or lon is None or lat != lat or lon != lon:
        return None
    best = None
    for loc in cfg.get("locations", []):
        d = _distance_m(lat, lon, loc["lat"], loc["lon"])
        if d <= loc.get("radius_m", DEFAULTS["radius_m"]) and (best is None or d < best[0]):
            best = (d, loc)
    return best[1] if best else None


def match_location(cfg: Config, lat: float | None, lon: float | None) -> tuple[str | None, float | None]:
    """(name, price per kWh) of the matched location, else (None, default price). Price None = unknown."""
    loc = match(cfg, lat, lon)
    return (loc["name"], loc["price_per_kwh"]) if loc else (None, cfg["default_price"])


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _applies(tariff: Tariff, local_dt: dt.datetime) -> bool:
    """A tariff with `days = ["sat", "sun"]` only applies on those weekdays (of the instant's local date)."""
    days = tariff.get("days")
    return not days or local_dt.weekday() in {WEEKDAYS[d.lower()[:3]] for d in days}


def price_at(loc: Pricing, local_dt: dt.datetime) -> float:
    """Price per kWh at a local datetime: the first matching [[location.tariff]], else the base price.

    A window like from = "23:00", to = "07:00" crosses midnight; from = to means the whole day."""
    now = local_dt.hour * 60 + local_dt.minute
    for t in loc.get("tariff", []):
        a, b = _minutes(t["from"]), _minutes(t["to"])
        if _applies(t, local_dt) and ((a <= now < b) if a < b else (now >= a or now < b)):
            return t["price_per_kwh"]
    return loc["price_per_kwh"]


def cheapest_price(loc: Pricing, local_dt: dt.datetime | None = None) -> float:
    """Lowest price per kWh on offer: the base price or any tariff.

    With `local_dt`, only tariffs that apply on that weekday count, so a weekend-only rate is not offered
    as an alternative to a weekday charge (you cannot move a Tuesday charge to Saturday)."""
    prices = [loc["price_per_kwh"]] + [
        t["price_per_kwh"] for t in loc.get("tariff", []) if local_dt is None or _applies(t, local_dt)
    ]
    return min(prices)


def next_cheaper_start(loc: Pricing, local_dt: dt.datetime) -> dt.datetime | None:
    """Start (local datetime) of a cheaper rate beginning within the next 24 hours, or None."""
    now_price = price_at(loc, local_dt)
    best = None
    # Midnight covers day-of-week (`days`) tariff transitions.
    times = {(0, 0)} | {divmod(_minutes(t[k]), 60) for t in loc.get("tariff", []) for k in ("from", "to")}
    for h, m in times:
        for add in (0, 1):
            cand = (local_dt + dt.timedelta(days=add)).replace(hour=h, minute=m, second=0, microsecond=0)
            in_window = local_dt < cand <= local_dt + dt.timedelta(hours=24)
            if in_window and price_at(loc, cand) < now_price and (best is None or cand < best):
                best = cand
    return best


def service_status(cfg: Config, days: float | None, km: float | None) -> ServiceStatus:
    """'ok' | 'soon' (within the warn thresholds) | 'overdue', for whichever limit is closest."""
    if (days is not None and days <= 0) or (km is not None and km <= 0):
        return "overdue"
    soon = cfg["service"]
    if (days is not None and days <= soon["warn_days"]) or (km is not None and km <= soon["warn_km"]):
        return "soon"
    return "ok"


def air_status(cfg: Config, pm25: float | None) -> AirStatus | None:
    """'good' | 'moderate' | 'high' for a PM2.5 reading against the [air] limits; None without a reading."""
    if pm25 is None or pm25 != pm25:
        return None
    return "good" if pm25 <= cfg["air"]["good"] else "moderate" if pm25 <= cfg["air"]["moderate"] else "high"
