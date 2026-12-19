"""Optional config.toml: poll intervals and priced locations (see config.example.toml)."""
import datetime as dt
import math
import os
import tomllib

DEFAULT_PATH = "config.toml"
DEFAULTS = {"interval": 300, "interval_active": 60, "radius_m": 150}
REPORT_DEFAULTS = {
    "enabled": True,
    "timezone": "Europe/Paris",
    "provider": None,
    "model": None,
    "base_url": None,
    "schedule": "08:15",
}
SERVICE_DEFAULTS = {"warn_days": 30, "warn_km": 1500}
ALERT_DEFAULTS = {"stale_hours": 6}
AIR_DEFAULTS = {"good": 5, "moderate": 15}   # PM2.5 limits (assumed ug/m3), after the WHO 2021 annual and 24-hour guidelines


def _env_str(name, default=None):
    v = os.environ.get(name, "").strip()
    return v or default


def _env_int(name, default):
    v = _env_str(name)
    return int(v) if v is not None else int(default)


def _env_float(name, default):
    v = _env_str(name)
    return float(v) if v is not None else default


def _env_num(name, default):
    v = _env_str(name)
    if v is None:
        return default
    return float(v) if "." in v else int(v)


def _env_bool(name, default):
    v = _env_str(name)
    if v is None:
        return default
    low = v.lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid boolean for {name}: {v!r}")


def parse_schedule(val):
    """Parse a daily report schedule as 'HH:MM', or None when disabled."""
    if val is None or val is False:
        return None
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("", "off", "false", "0", "no", "none", "disabled"):
            return None
        parts = low.split(":")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() and len(parts[1]) == 2:
            h, m = int(parts[0]), int(parts[1])
            if 0 <= h <= 23 and 0 <= m <= 59:
                return f"{h:02d}:{m:02d}"
    raise ValueError(f"invalid report schedule: {val!r}; expected HH:MM or 'off'")


def load(path=None):
    path = path or os.environ.get("CONFIG_PATH", DEFAULT_PATH)
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        raw = {}
    poll = {**DEFAULTS, **raw.get("poll", {})}
    report = {**REPORT_DEFAULTS, **raw.get("report", {})}
    service = {**SERVICE_DEFAULTS, **raw.get("service", {})}
    alerts = {**ALERT_DEFAULTS, **raw.get("alerts", {})}
    air = {**AIR_DEFAULTS, **raw.get("air", {})}
    ambient_tz = (_env_str("TZ") or "").lstrip(":") or None
    tz = (_env_str("POLESTAR_TIMEZONE") or raw.get("timezone") or raw.get("report", {}).get("timezone")
          or ambient_tz or REPORT_DEFAULTS["timezone"])
    raw_sched = _env_str("REPORT_SCHEDULE")
    sched = report["schedule"] if raw_sched is None else raw_sched
    return {
        "vin": _env_str("POLESTAR_VIN") or (raw.get("vin") or "").strip() or None,
        "timezone": tz,
        "interval": _env_int("POLL_INTERVAL", poll["interval"]),
        "interval_active": _env_int("POLL_INTERVAL_ACTIVE", poll["interval_active"]),
        "report": {
            **report,
            "enabled": _env_bool("REPORT_ENABLED", report["enabled"]),
            "provider": _env_str("REPORT_PROVIDER", report["provider"]),
            "model": _env_str("REPORT_MODEL", report["model"]),
            "base_url": _env_str("REPORT_BASE_URL", report["base_url"]),
            "schedule": parse_schedule(sched),
            "timezone": tz,
        },
        "co2_g_per_kwh": _env_float("CO2_G_PER_KWH", raw.get("co2", {}).get("g_per_kwh")),
        "service": {
            "warn_days": _env_int("SERVICE_WARN_DAYS", service["warn_days"]),
            "warn_km": _env_int("SERVICE_WARN_KM", service["warn_km"]),
        },
        "alerts": {
            "stale_hours": _env_num("STALE_HOURS", alerts["stale_hours"]),
        },
        "air": {
            "good": _env_num("AIR_GOOD", air["good"]),
            "moderate": _env_num("AIR_MODERATE", air["moderate"]),
        },
        "default_price": _env_float("DEFAULT_PRICE_PER_KWH", raw.get("pricing", {}).get("default_price_per_kwh")),
        "locations": [
            {"radius_m": DEFAULTS["radius_m"], **loc} for loc in raw.get("location", [])
        ],
    }


def resolve_vin(db, vin=None):
    """Explicit vin, else configured vin (`POLESTAR_VIN` / `config.toml`), else the first VIN in `snapshots`."""
    v = vin or load()["vin"]
    if v:
        return v
    row = db.execute("SELECT vin FROM snapshots ORDER BY vin LIMIT 1").fetchone()
    return row[0] if row else None


def _distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(a))


def match(cfg, lat, lon):
    """The nearest configured location whose radius contains the point, else None."""
    if lat is None or lon is None or lat != lat or lon != lon:
        return None
    best = None
    for loc in cfg.get("locations", []):
        d = _distance_m(lat, lon, loc["lat"], loc["lon"])
        if d <= loc.get("radius_m", DEFAULTS["radius_m"]) and (best is None or d < best[0]):
            best = (d, loc)
    return best[1] if best else None


def match_location(cfg, lat, lon):
    """(name, price per kWh) of the matched location, else (None, default price). Price None = unknown."""
    loc = match(cfg, lat, lon)
    return (loc["name"], loc["price_per_kwh"]) if loc else (None, cfg["default_price"])


def _minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _applies(tariff, local_dt):
    """A tariff with `days = ["sat", "sun"]` only applies on those weekdays (of the instant's local date)."""
    days = tariff.get("days")
    return not days or local_dt.weekday() in {WEEKDAYS[d.lower()[:3]] for d in days}


def price_at(loc, local_dt):
    """Price per kWh at a local datetime: the first matching [[location.tariff]], else the base price.

    A window like from = "23:00", to = "07:00" crosses midnight; from = to means the whole day."""
    now = local_dt.hour * 60 + local_dt.minute
    for t in loc.get("tariff", []):
        a, b = _minutes(t["from"]), _minutes(t["to"])
        if _applies(t, local_dt) and ((a <= now < b) if a < b else (now >= a or now < b)):
            return t["price_per_kwh"]
    return loc["price_per_kwh"]


def cheapest_price(loc, local_dt=None):
    """Lowest price per kWh on offer: the base price or any tariff.

    With `local_dt`, only tariffs that apply on that weekday count, so a weekend-only rate is not offered
    as an alternative to a weekday charge (you cannot move a Tuesday charge to Saturday)."""
    prices = [loc["price_per_kwh"]] + [t["price_per_kwh"] for t in loc.get("tariff", [])
                                      if local_dt is None or _applies(t, local_dt)]
    return min(prices)


def next_cheaper_start(loc, local_dt):
    """Start (local datetime) of a cheaper rate beginning within the next 24 hours, or None."""
    now_price = price_at(loc, local_dt)
    best = None
    # Midnight covers day-of-week (`days`) tariff transitions.
    times = {(0, 0)} | {divmod(_minutes(t[k]), 60) for t in loc.get("tariff", []) for k in ("from", "to")}
    for h, m in times:
        for add in (0, 1):
            cand = (local_dt + dt.timedelta(days=add)).replace(hour=h, minute=m, second=0, microsecond=0)
            if local_dt < cand <= local_dt + dt.timedelta(hours=24) and price_at(loc, cand) < now_price:
                if best is None or cand < best:
                    best = cand
    return best


def service_status(cfg, days, km):
    """'ok' | 'soon' (within the warn thresholds) | 'overdue', for whichever limit is closest."""
    if (days is not None and days <= 0) or (km is not None and km <= 0):
        return "overdue"
    soon = cfg["service"]
    if (days is not None and days <= soon["warn_days"]) or (km is not None and km <= soon["warn_km"]):
        return "soon"
    return "ok"


def air_status(cfg, pm25):
    """'good' | 'moderate' | 'high' for a PM2.5 reading against the [air] limits; None without a reading."""
    if pm25 is None or pm25 != pm25:
        return None
    return "good" if pm25 <= cfg["air"]["good"] else "moderate" if pm25 <= cfg["air"]["moderate"] else "high"
