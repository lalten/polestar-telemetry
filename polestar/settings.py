"""SQLite-backed UI settings store: typed registry, validation, and CRUD helpers."""

import datetime as dt
import json
import math
import os
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard
from urllib.parse import urlparse
from urllib.request import pathname2url
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_RADIUS_M = 150
MAX_LOCATION_NAME = 40
VALID_PROVIDERS = ("anthropic", "openai", "gemini", "mistral", "xai")
VALID_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


# a [[location.tariff]] window: from = "23:00", to = "07:00", optionally only on some weekdays
Tariff = TypedDict("Tariff", {"from": str, "to": str, "price_per_kwh": float, "days": NotRequired[list[str]]})


class Pricing(TypedDict):
    price_per_kwh: float  # base price, where no tariff window applies
    tariff: NotRequired[list[Tariff]]


class Location(Pricing):
    name: str
    lat: float
    lon: float
    radius_m: float
    session_fee: NotRequired[float]


class Spec(TypedDict):
    type: Literal["timezone", "float", "int", "num", "str", "url", "bool", "enum", "locations"]
    secret: bool  # a credential or webhook URL: write-only in the UI
    nullable: NotRequired[bool]
    min: NotRequired[float]
    gt: NotRequired[float]
    max: NotRequired[float]
    max_len: NotRequired[int]
    no_whitespace: NotRequired[bool]
    choices: NotRequired[tuple[str, ...]]


# Registry of all UI-editable settings (bootstrap keys db_path, auth.*, backup.dir are excluded).
SPECS: dict[str, Spec] = {
    "timezone": {"type": "timezone", "secret": False},
    "battery_kwh": {"type": "float", "min": 40.0, "max": 150.0, "secret": False},
    "polestar.vin": {"type": "str", "nullable": True, "max_len": 64, "no_whitespace": True, "secret": False},
    "polestar.app_id": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "polestar.secret": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "polestar.account_id": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "polestar.m2m_endpoint": {"type": "url", "nullable": True, "secret": False},
    "poll.interval": {"type": "int", "min": 10, "max": 86400, "secret": False},
    "poll.interval_active": {"type": "int", "min": 10, "max": 86400, "secret": False},
    "service.warn_days": {"type": "int", "min": 0, "secret": False},
    "service.warn_km": {"type": "int", "min": 0, "secret": False},
    "air.good": {"type": "num", "min": 0, "secret": False},
    "air.moderate": {"type": "num", "min": 0, "secret": False},
    "co2.g_per_kwh": {"type": "float", "nullable": True, "min": 0, "secret": False},
    "alerts.stale_hours": {"type": "num", "gt": 0, "secret": False},
    "alerts.heartbeat_url": {"type": "url", "nullable": True, "secret": True},
    "alerts.notify_url": {"type": "url", "nullable": True, "secret": True},
    "carstatsviewer.username": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "carstatsviewer.password": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "backup.keep": {"type": "int", "min": 0, "secret": False},
    "backup.interval_hours": {"type": "num", "gt": 0, "secret": False},
    "report.enabled": {"type": "bool", "secret": False},
    "report.provider": {"type": "enum", "choices": VALID_PROVIDERS, "nullable": True, "secret": False},
    "report.model": {"type": "str", "nullable": True, "max_len": 128, "secret": False},
    "report.base_url": {"type": "url", "nullable": True, "secret": False},
    "report.anthropic_api_key": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "report.openai_api_key": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "report.gemini_api_key": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "report.mistral_api_key": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "report.xai_api_key": {"type": "str", "nullable": True, "max_len": 512, "secret": True},
    "pricing.default_price_per_kwh": {"type": "float", "nullable": True, "min": 0, "secret": False},
    "locations": {"type": "locations", "secret": False},
}


def is_secret(key: str) -> bool:
    """True if the setting key stores a secret credential or webhook URL."""
    spec = SPECS.get(key)
    return bool(spec and spec.get("secret"))


def _is_number(value: object) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _validate_url(key: str, value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a URL string")
    text = value.strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{key} must be a valid http:// or https:// URL")
    return text


def _validate_num_bounds(key: str, value: float, spec: Spec) -> None:
    if "min" in spec and value < spec["min"]:
        raise ValueError(f"{key} must be at least {spec['min']}")
    if "gt" in spec and value <= spec["gt"]:
        raise ValueError(f"{key} must be greater than {spec['gt']}")
    if "max" in spec and value > spec["max"]:
        raise ValueError(f"{key} must be at most {spec['max']}")


def _validate_tariff(loc_name: str, idx: int, tariff: object) -> Tariff:
    if not isinstance(tariff, dict):
        raise ValueError(f"location {loc_name!r} tariff #{idx + 1} must be an object")
    frm = str(tariff.get("from", "")).strip()
    to = str(tariff.get("to", "")).strip()
    if not HHMM_RE.match(frm):
        raise ValueError(f"location {loc_name!r} tariff #{idx + 1} 'from' must be HH:MM")
    if not HHMM_RE.match(to):
        raise ValueError(f"location {loc_name!r} tariff #{idx + 1} 'to' must be HH:MM")
    price = tariff.get("price_per_kwh")
    if not _is_number(price) or price < 0:
        raise ValueError(f"location {loc_name!r} tariff #{idx + 1} price_per_kwh must be >= 0")
    out: Tariff = {"from": frm, "to": to, "price_per_kwh": float(price)}
    days = tariff.get("days")
    if days is not None:
        if not isinstance(days, list):
            raise ValueError(f"location {loc_name!r} tariff #{idx + 1} days must be a list")
        norm_days = []
        seen = set()
        for raw_day in days:
            d = str(raw_day).strip().lower()[:3]
            if d not in VALID_DAYS:
                raise ValueError(f"location {loc_name!r} tariff #{idx + 1} has invalid day {raw_day!r}")
            if d not in seen:
                seen.add(d)
                norm_days.append(d)
        if norm_days:
            out["days"] = norm_days
    return out


def _validate_locations(value: object) -> list[Location]:
    if not isinstance(value, list):
        raise ValueError("locations must be a list of location objects")
    out = []
    seen_names = set()
    for idx, loc in enumerate(value):
        if not isinstance(loc, dict):
            raise ValueError(f"location #{idx + 1} must be an object")
        name = " ".join(str(loc.get("name", "")).split())
        if not name:
            raise ValueError(f"location #{idx + 1} name cannot be empty")
        if len(name) > MAX_LOCATION_NAME:
            raise ValueError(f"location {name!r} name must be at most {MAX_LOCATION_NAME} characters")
        low = name.lower()
        if low in seen_names:
            raise ValueError(f"duplicate location name: {name!r}")
        seen_names.add(low)

        lat = loc.get("lat")
        lon = loc.get("lon")
        if not _is_number(lat) or not (-90 <= lat <= 90):
            raise ValueError(f"location {name!r} latitude must be between -90 and 90")
        if not _is_number(lon) or not (-180 <= lon <= 180):
            raise ValueError(f"location {name!r} longitude must be between -180 and 180")

        radius_raw = loc.get("radius_m", DEFAULT_RADIUS_M)
        if radius_raw is None:
            radius_raw = DEFAULT_RADIUS_M
        if not _is_number(radius_raw) or radius_raw <= 0:
            raise ValueError(f"location {name!r} radius_m must be greater than 0")

        price = loc.get("price_per_kwh")
        if not _is_number(price) or price < 0:
            raise ValueError(f"location {name!r} price_per_kwh must be >= 0")

        item: Location = {
            "name": name,
            "lat": float(lat),
            "lon": float(lon),
            "radius_m": int(radius_raw) if float(radius_raw).is_integer() else float(radius_raw),
            "price_per_kwh": float(price),
        }

        fee = loc.get("session_fee")
        if fee is not None:
            if not _is_number(fee) or fee < 0:
                raise ValueError(f"location {name!r} session_fee must be >= 0")
            item["session_fee"] = float(fee)

        raw_tariffs = loc.get("tariff")
        if raw_tariffs is not None:
            if not isinstance(raw_tariffs, list):
                raise ValueError(f"location {name!r} tariff must be a list")
            tariffs = [_validate_tariff(name, t_idx, t) for t_idx, t in enumerate(raw_tariffs)]
            if tariffs:
                item["tariff"] = tariffs

        out.append(item)
    return out


def validate_value(key: str, value: Any) -> Any:
    """Validate and normalize a setting value against SPECS."""
    if key not in SPECS:
        raise ValueError(f"Unknown or non-UI-editable setting: {key!r}")
    spec = SPECS[key]
    kind = spec["type"]

    if value is None:
        if spec.get("nullable"):
            return None
        raise ValueError(f"{key} cannot be empty")

    if kind == "timezone":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("timezone must be a valid IANA timezone name")
        tz = value.strip()
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as e:
            raise ValueError(f"invalid timezone: {tz!r}") from e
        return tz

    if kind == "str":
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        text = value.strip()
        if not text:
            if spec.get("nullable"):
                return None
            raise ValueError(f"{key} cannot be empty")
        if spec.get("no_whitespace") and any(ch.isspace() for ch in text):
            raise ValueError(f"{key} cannot contain whitespace")
        if "max_len" in spec and len(text) > spec["max_len"]:
            raise ValueError(f"{key} must be at most {spec['max_len']} characters")
        return text

    if kind == "url":
        return _validate_url(key, value)

    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value

    if kind == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"{key} must be an integer")
        _validate_num_bounds(key, value, spec)
        return value

    if kind == "float":
        if not _is_number(value):
            raise ValueError(f"{key} must be a finite number")
        val = float(value)
        _validate_num_bounds(key, val, spec)
        return val

    if kind == "num":
        if not _is_number(value):
            raise ValueError(f"{key} must be a finite number")
        val = int(value) if isinstance(value, int) else float(value)
        _validate_num_bounds(key, val, spec)
        return val

    if kind == "enum":
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        text = value.strip().lower()
        if not text:
            if spec.get("nullable"):
                return None
            raise ValueError(f"{key} cannot be empty")
        if text not in spec["choices"]:
            allowed = ", ".join(spec["choices"])
            raise ValueError(f"{key} must be one of: {allowed}")
        return text

    if kind == "locations":
        return _validate_locations(value)

    raise ValueError(f"Unsupported setting type for {key!r}: {kind!r}")


def load_overrides(db: sqlite3.Connection) -> dict[str, Any]:
    """Return {key: decoded_value} for all known UI settings stored in the database."""
    try:
        rows = db.execute("SELECT key, value FROM settings").fetchall()
    except sqlite3.OperationalError:
        return {}
    out = {}
    for key, raw in rows:
        if key not in SPECS:
            continue
        out[key] = json.loads(raw)
    return out


def load_overrides_from_path(db_path: str | os.PathLike[str] | None) -> dict[str, Any]:
    """Safely read UI setting overrides from a SQLite path; returns {} if missing."""
    if not db_path or not Path(db_path).exists():
        return {}
    uri = f"file:{pathname2url(os.path.abspath(db_path))}?mode=ro"  # noqa: PTH100 - resolve() follows symlinks
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            return load_overrides(db)
    except sqlite3.OperationalError:
        return {}


def set_setting(db: sqlite3.Connection, key: str, value: Any) -> dict[str, Any]:
    """Validate and persist a single UI setting override."""
    return set_many(db, {key: value})


def set_many(db: sqlite3.Connection, items: dict[str, Any]) -> dict[str, Any]:
    """Validate all items first, then persist them atomically."""
    validated = {key: validate_value(key, value) for key, value in items.items()}
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    rows = [(key, json.dumps(val, ensure_ascii=False), now) for key, val in validated.items()]
    with db:
        db.executemany(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            rows,
        )
    return validated


def clear_setting(db: sqlite3.Connection, key: str) -> None:
    """Delete a single UI setting override so env/config.toml/default takes effect again."""
    clear_many(db, (key,))


def clear_many(db: sqlite3.Connection, keys: Iterable[str]) -> None:
    """Delete multiple UI setting overrides atomically."""
    key_list = list(keys)
    for key in key_list:
        if key not in SPECS:
            raise ValueError(f"Unknown or non-UI-editable setting: {key!r}")
    if not key_list:
        return
    placeholders = ",".join("?" for _ in key_list)
    with db:
        db.execute(f"DELETE FROM settings WHERE key IN ({placeholders})", key_list)  # noqa: S608 - only ? placeholders
