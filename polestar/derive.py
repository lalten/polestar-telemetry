"""Derive trips and charge sessions from stored snapshots.

Snapshots are sparse and event-driven, so everything here is an estimate:
energy comes from SoC deltas x battery capacity (BATTERY_KWH) or from
integrating reported charging power.
"""

import datetime as dt
import json
import os
import sqlite3
from bisect import bisect_left
from contextlib import closing
from typing import Any, Literal

import pandas as pd

from . import config
from .insights import availability_states

BATTERY_KWH = config.DEFAULT_BATTERY_KWH  # usable capacity default (kWh); tests may monkeypatch this


def default_battery_kwh(cfg: config.Config | None = None) -> float:
    if BATTERY_KWH != config.DEFAULT_BATTERY_KWH:
        return float(BATTERY_KWH)
    return float((cfg if cfg is not None else config.load())["battery_kwh"])


MIN_KM_FOR_ENERGY = 3  # SoC moves in 1 % steps (~0.8 kWh): shorter trips get no energy estimate
MAX_TRIP_HOURS_FOR_ENERGY = 12  # longer driving windows usually mean a missed stop event / telemetry gap
MAX_SOC_GAIN_PCT = 10  # downhill regen can gain SoC; larger gains signal an unrecorded charge
TRIP_GAP_S = 15 * 60  # fallback (no usage-mode data): odometer readings further apart than this start a new trip
CHARGE_GAP_S = 2 * 3600  # charging readings further apart than this start a new session
CHARGING_STATES = {
    "CHARGING_STATUS_V2_CHARGING",
    "CHARGING_STATUS_V2_CHARGING_IS_EN_ROUTE",
    "CHARGING_STATUS_V2_CHARGING_TOWARDS_MIN_SOC",
    "CHARGING_STATUS_V2_SMART_CHARGING",
}


def load(db: sqlite3.Connection, domain: str, vin: str | None = None) -> pd.DataFrame:
    """Snapshots of one domain as a DataFrame (payload keys flattened), sorted by time."""
    v = config.resolve_vin(db, vin)
    if v is None:
        return pd.DataFrame()
    rows = db.execute(
        "SELECT ts, payload FROM snapshots WHERE vin = ? AND domain = ? ORDER BY ts", (v, domain)
    ).fetchall()
    df = pd.json_normalize([json.loads(p) for _, p in rows])
    if df.empty:
        return df
    df.insert(0, "time", pd.to_datetime([t for t, _ in rows], unit="s", utc=True))
    return df


def numeric(df: pd.DataFrame, col: str) -> pd.Series:
    """`df[col]` as numbers: NaN where not numeric, or everywhere when the column is missing."""
    return pd.to_numeric(df[col], errors="coerce") if col in df else pd.Series(float("nan"), index=df.index)


def _asof(
    df: pd.DataFrame,
    times: pd.Series,
    cols: list[str],
    direction: Literal["backward", "forward", "nearest"] = "backward",
    tolerance: dt.timedelta | None = dt.timedelta(hours=1),
) -> pd.DataFrame:
    """Nearest value of `cols` at/before (or at/after) each time, within `tolerance` (None = any)."""
    if df.empty:
        return pd.DataFrame({c: [float("nan")] * len(times) for c in cols})
    # normalise both sides to UTC/ns: callers may hold local-tz or different-resolution times
    utc_ns = "datetime64[ns, UTC]"
    left = pd.DataFrame({"time": pd.to_datetime(times, utc=True).astype(utc_ns)})
    right = (
        df[["time", *cols]]
        .assign(time=pd.to_datetime(df["time"], utc=True).astype(utc_ns))
        .sort_values("time", kind="stable")
    )
    out = pd.merge_asof(
        left,
        right,
        on="time",
        direction=direction,
        tolerance=tolerance,
    )
    return out[cols]


def _driving_windows(availability: pd.DataFrame) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """(start, end) of each completed drive from availability events; each window is its own trip.
    Any non-Driving state (Parked or Unknown/inconclusive) closes an open window so sparse data
    cannot bridge across days. A drive still in progress has no end yet and is left out."""
    a = availability_states(availability)
    wins, start = [], None
    for t, state in zip(a["time"], a["state"], strict=True):
        if state == "Driving" and start is None:
            start = t
        elif state != "Driving" and start is not None:
            wins.append((start, t))
            start = None
    return wins


def _trips_from_windows(odometer: pd.DataFrame, availability: pd.DataFrame) -> pd.DataFrame:
    """Trips from driving windows: the car reports the odometer only when a drive starts and ends, so the
    distance is the odometer change across the window. Start value: the last reading before it. End value:
    the latest reading up to 10 minutes after it (the end reading can arrive just before the mode change),
    but never past the start of the next drive."""
    o = odometer.dropna(subset=["odometerMeters"]).sort_values("time")
    wins = _driving_windows(availability)
    rows = []
    for i, (s_, e_) in enumerate(wins):
        limit = e_ + pd.Timedelta(minutes=10)
        if i + 1 < len(wins):
            limit = min(limit, wins[i + 1][0])
        before = o[o["time"] <= s_]
        after = o[(o["time"] > s_) & (o["time"] <= limit)]
        if before.empty or after.empty:
            continue
        km = (after["odometerMeters"].max() - before["odometerMeters"].iloc[-1]) / 1000
        if km > 0:
            rows.append({"start": s_, "end": e_, "km": km})
    return pd.DataFrame(rows, columns=["start", "end", "km"])


def _trips_from_odometer(odometer: pd.DataFrame) -> pd.DataFrame:
    """Fallback without usage-mode data: a run of increasing odometer readings with no big gaps."""
    o = odometer.dropna(subset=["odometerMeters"]).sort_values("time").reset_index(drop=True)
    o["km_total"] = o["odometerMeters"] / 1000
    moved = o["km_total"].diff() > 0
    gap = o["time"].diff().dt.total_seconds() > TRIP_GAP_S
    # A reading belongs to a trip if the odometer rose since the previous reading;
    # the trip starts at the previous reading (where the car was last stationary).
    trip_id = (~moved | gap).cumsum()
    rows = []
    for _, g in o[moved].groupby(trip_id[moved]):
        first = o.loc[g.index[0] - 1]
        last = g.iloc[-1]
        rows.append({"start": first["time"], "end": last["time"], "km": last["km_total"] - first["km_total"]})
    return pd.DataFrame(rows, columns=["start", "end", "km"])


def _has_charging_between(charge_times: list[pd.Timestamp], starts: pd.Series, ends: pd.Series) -> list[bool]:
    """True for each (start, end) pair that encloses any timestamp in sorted `charge_times`."""
    out = []
    for s, e in zip(starts, ends, strict=True):
        if pd.isna(s) or pd.isna(e) or e < s:
            out.append(False)
            continue
        i = bisect_left(charge_times, s)
        out.append(i < len(charge_times) and charge_times[i] <= e)
    return out


def avg_consumption(trips: pd.DataFrame) -> float:
    """kWh per 100 km over the trips that have an energy estimate (NaN when none do)."""
    valid = trips.dropna(subset=["kwh"]) if len(trips) else trips
    km = valid["km"].sum() if len(valid) else 0.0
    return valid["kwh"].sum() / km * 100 if km > 0 else float("nan")


def trips(
    odometer: pd.DataFrame,
    battery: pd.DataFrame,
    location: pd.DataFrame | None = None,
    availability: pd.DataFrame | None = None,
    battery_kwh: float | None = None,
) -> pd.DataFrame:
    """One row per trip. With `availability` (usage-mode events) trips are the driving windows; otherwise
    runs of increasing odometer readings. `battery_kwh` overrides the module default for the energy estimate."""
    cols = ["start", "end", "km", "minutes", "avg_kmh", "soc_start", "soc_end", "kwh", "kwh_per_100km"]
    if odometer.empty or "odometerMeters" not in odometer:
        return pd.DataFrame(columns=cols)
    if availability is not None and not availability.empty and "usageMode" in availability:
        t = _trips_from_windows(odometer, availability)
    else:
        t = _trips_from_odometer(odometer)
    if t.empty:
        return pd.DataFrame(columns=cols)
    t["minutes"] = (t["end"] - t["start"]).dt.total_seconds() / 60
    t["avg_kmh"] = t["km"] / (t["minutes"] / 60)
    col = "batteryChargeLevelPercentage"
    same_reading = pd.Series(False, index=t.index)
    charged = pd.Series(False, index=t.index)
    if battery.empty or col not in battery:
        t["soc_start"] = t["soc_end"] = float("nan")
    else:
        status_ch = battery["chargingStatusV2"].isin(CHARGING_STATES) if "chargingStatusV2" in battery else False
        power_ch = (
            pd.to_numeric(battery["chargingPowerWatts"], errors="coerce").fillna(0) > 0
            if "chargingPowerWatts" in battery
            else False
        )
        b = battery.assign(at=battery["time"], charging=status_ch | power_ch)
        valid = b[col].notna()
        start_m = _asof(b[valid], t["start"], [col, "at"])
        t["soc_start"] = start_m[col].to_numpy()
        # Post-drive SoC stops at 10 min, the next drive, or charging start; pick the closer idle reading.
        before = _asof(b[valid & ~b["charging"]], t["end"], [col, "at"])
        after = _asof(b[valid | b["charging"]], t["end"], [col, "at", "charging"], "forward", dt.timedelta(minutes=10))
        end, next_start = pd.to_datetime(t["end"], utc=True), pd.to_datetime(t["start"], utc=True).shift(-1)
        before_at, after_at = pd.to_datetime(before["at"], utc=True), pd.to_datetime(after["at"], utc=True)
        closer_after = before[col].isna() | ((after_at - end) <= (end - before_at))
        use_after = after[col].notna() & ~after["charging"].eq(True) & ~(after_at > next_start) & closer_after
        t["soc_end"] = after[col].where(use_after, before[col]).to_numpy()
        start_at = pd.to_datetime(start_m["at"], utc=True).astype("datetime64[ns, UTC]")
        end_at = pd.to_datetime(after_at.where(use_after, before_at), utc=True).astype("datetime64[ns, UTC]")
        charge_times = sorted(pd.to_datetime(b.loc[b["charging"], "at"], utc=True).astype("datetime64[ns, UTC]"))
        same_reading = pd.Series((start_at.notna() & end_at.notna() & (end_at <= start_at)).to_numpy(), index=t.index)
        charged = pd.Series(_has_charging_between(charge_times, start_at, end_at), index=t.index)
    kwh = float(battery_kwh) if battery_kwh is not None else default_battery_kwh()
    t["kwh"] = (t["soc_start"] - t["soc_end"]) / 100 * kwh
    t["kwh_per_100km"] = t["kwh"] / t["km"] * 100
    bad_energy = (
        (t["km"] < MIN_KM_FOR_ENERGY)
        | (t["minutes"] > MAX_TRIP_HOURS_FOR_ENERGY * 60)
        | ((t["soc_end"] - t["soc_start"]) > MAX_SOC_GAIN_PCT)
        | same_reading
        | charged
    )
    t.loc[bad_energy, ["kwh", "kwh_per_100km"]] = float("nan")
    return t[cols]


def charge_sessions(battery: pd.DataFrame, battery_kwh: float | None = None) -> pd.DataFrame:
    """One row per charging session (consecutive charging readings). `battery_kwh` overrides the default."""
    cols = [
        "start",
        "end",
        "minutes",
        "soc_start",
        "soc_end",
        "kwh_from_soc",
        "kwh_from_power",
        "peak_kw",
        "type",
        "median_amps",
        "partial",
    ]
    if battery.empty or "chargingStatusV2" not in battery:
        return pd.DataFrame(columns=cols)
    b = battery.sort_values("time").reset_index(drop=True)
    charging = b["chargingStatusV2"].isin(CHARGING_STATES)
    # A session ends at the first non-charging reading, or after a long silence.
    gap = b["time"].diff().dt.total_seconds() > CHARGE_GAP_S
    sid = (charging.ne(charging.shift()) | gap).cumsum()
    rows = []
    kwh_cap = float(battery_kwh) if battery_kwh is not None else default_battery_kwh()
    for _, g in b[charging].groupby(sid[charging]):
        first = g.index[0]
        # We only know when charging began if a non-charging reading precedes it without a long silence.
        partial = first == 0 or bool(charging.iloc[first - 1]) or bool(gap.iloc[first])
        hours = g["time"].diff().dt.total_seconds().fillna(0) / 3600
        power = numeric(g, "chargingPowerWatts").fillna(0) / 1000
        kwh_power = float(((power + power.shift().fillna(power)) / 2 * hours).sum())
        soc = pd.to_numeric(g["batteryChargeLevelPercentage"], errors="coerce")
        types = g["chargingType"].dropna() if "chargingType" in g else pd.Series(dtype=str)
        amps = (
            pd.to_numeric(g["chargingCurrentAmps"], errors="coerce")
            if "chargingCurrentAmps" in g
            else pd.Series(dtype=float)
        )
        rows.append(
            {
                "start": g["time"].iloc[0],
                "end": g["time"].iloc[-1],
                "minutes": (g["time"].iloc[-1] - g["time"].iloc[0]).total_seconds() / 60,
                "soc_start": soc.iloc[0],
                "soc_end": soc.iloc[-1],
                "kwh_from_soc": (soc.iloc[-1] - soc.iloc[0]) / 100 * kwh_cap,
                "kwh_from_power": kwh_power,
                "peak_kw": power.max(),
                "type": types.mode().iloc[0].removeprefix("CHARGING_TYPE_") if not types.empty else None,
                "median_amps": amps.median() if amps.notna().any() else None,
                "partial": partial,  # started before tracking: energy and SoC change are lower bounds
            }
        )
    return pd.DataFrame(rows, columns=cols)


def derive_all(path: str | os.PathLike[str] | None) -> tuple[pd.DataFrame, pd.DataFrame]:
    from .collect import connect

    with closing(connect(path)) as db:
        b, o, a = load(db, "battery"), load(db, "odometer"), load(db, "availability")
    return trips(o, b, availability=a), charge_sessions(b)


def idle_drain(battery: pd.DataFrame, trip_table: pd.DataFrame, tz: dt.tzinfo | str | None = None) -> pd.DataFrame:
    """Daily SoC lost while parked: drops between consecutive non-charging readings
    that do not overlap a trip. Returns columns date, soc_lost_pct."""
    if battery.empty or "batteryChargeLevelPercentage" not in battery:
        return pd.DataFrame(columns=["date", "soc_lost_pct"])
    b = battery.dropna(subset=["batteryChargeLevelPercentage"]).sort_values("time").reset_index(drop=True)
    charging = (
        b["chargingStatusV2"].isin(CHARGING_STATES) if "chargingStatusV2" in b else pd.Series(False, index=b.index)
    )
    prev = b.shift()
    drop = prev["batteryChargeLevelPercentage"] - b["batteryChargeLevelPercentage"]
    ok = (drop > 0) & ~charging & ~charging.shift(fill_value=False)
    for _, tr in trip_table.iterrows():
        ok &= ~((prev["time"] < tr["end"]) & (b["time"] > tr["start"]))
    times = b.loc[ok, "time"].dt.tz_convert(tz) if tz is not None else b.loc[ok, "time"]
    out = pd.DataFrame({"date": times.dt.date, "soc_lost_pct": drop[ok]})
    return out.groupby("date", as_index=False)[["soc_lost_pct"]].sum()


def _tou_cost(readings: pd.DataFrame, loc: dict[str, Any], tz: dt.tzinfo | str) -> tuple[float, float]:
    """Cost of one session under time-of-use tariffs: each reading interval's energy (trapezoid of the
    reported power) is split into one-minute steps and priced at the tariff in force at that local time."""
    r = readings.sort_values("time")
    t = r["time"].dt.tz_convert("UTC").tolist()
    kw = (numeric(r, "chargingPowerWatts").fillna(0) / 1000).tolist()
    cost = cheapest = 0.0
    for i in range(len(t) - 1):
        secs = (t[i + 1] - t[i]).total_seconds()
        if secs <= 0:
            continue
        energy = (kw[i] + kw[i + 1]) / 2 * secs / 3600
        steps = max(1, int(-(-secs // 60)))
        for k in range(steps):
            mid = (t[i] + pd.Timedelta(seconds=secs * (k + 0.5) / steps)).tz_convert(tz)
            cost += energy / steps * config.price_at(loc, mid)
            cheapest += energy / steps * config.cheapest_price(loc, mid)
    return cost, cheapest


def price_sessions(
    sessions: pd.DataFrame,
    location: pd.DataFrame,
    cfg: config.Config,
    battery: pd.DataFrame | None = None,
    manual: dict[int, float] | None = None,
    locations: dict[int, str] | None = None,
) -> pd.DataFrame:
    """Add location, price_per_kwh, fee and cost (EUR) to charge sessions. cost = energy + the location's
    optional `session_fee` (fixed amount per session); price_per_kwh is the energy price only.

    The car is assumed to be where it last reported a position before the session started. A location
    with [[location.tariff]] windows is priced per reading interval (needs `battery`); price_per_kwh is
    then the effective average.

    `manual` ({start epoch seconds: total paid}, see costs.py) replaces the estimate of those sessions:
    cost is the amount entered, there is no saving to show, and `manual` is True.

    `locations` ({start epoch seconds: name}, see costs.py) overrides the detected place: a config.toml location
    name is priced with its tariff and fee, any other name is a label priced at the default price;
    `location_manual` is then True."""
    out = sessions.copy()
    lat_col, lon_col = "coordinate.latitude", "coordinate.longitude"
    if len(out) and not location.empty and lat_col in location:
        pos = _asof(location, out["start"], [lat_col, lon_col], tolerance=None)
        locs = [config.match(cfg, la, lo) for la, lo in zip(pos[lat_col], pos[lon_col], strict=True)]
    else:
        locs = [None] * len(out)
    set_by_hand = [(locations or {}).get(int(t.timestamp())) for t in out["start"]]
    by_name = {x["name"]: x for x in cfg["locations"]}
    locs = [by_name.get(n) if n else loc for n, loc in zip(set_by_hand, locs, strict=True)]
    tz = cfg.get("timezone", "Europe/Paris")
    names, prices, costs, cheapest_costs, fees = [], [], [], [], []
    for (_, sess), loc, label in zip(out.iterrows(), locs, set_by_hand, strict=True):
        name = label or (loc["name"] if loc else None)
        price = loc["price_per_kwh"] if loc else cfg["default_price"]
        cost = sess["kwh_from_power"] * price if price is not None else float("nan")
        cheapest = cost  # no tariff windows: nothing cheaper to compare with
        if loc and loc.get("tariff") and battery is not None and not battery.empty:
            window = battery[(battery["time"] >= sess["start"]) & (battery["time"] <= sess["end"])]
            if len(window) > 1:
                cost, cheapest = _tou_cost(window, loc, tz)
                price = cost / sess["kwh_from_power"] if sess["kwh_from_power"] else price
        fee = float(loc.get("session_fee") or 0) if loc else 0.0  # fixed charge per session at this place
        if fee and pd.notna(cost):
            cost, cheapest = cost + fee, cheapest + fee  # a fee does not change what timing could save
        names.append(name)
        prices.append(price)
        costs.append(cost)
        cheapest_costs.append(cheapest)
        fees.append(fee)
    out["location"] = names
    out["location_manual"] = pd.Series([n is not None for n in set_by_hand], index=out.index, dtype=bool)
    out["fee"] = pd.Series(fees, index=out.index, dtype=float)
    out["price_per_kwh"] = pd.to_numeric(pd.Series(prices, index=out.index), errors="coerce")
    out["cost"] = pd.Series(costs, index=out.index, dtype=float)
    # what the same energy would have cost at the location's cheapest rate (moving it all off-peak)
    out["cost_cheapest"] = pd.Series(cheapest_costs, index=out.index, dtype=float)
    out["saving"] = out["cost"] - out["cost_cheapest"]
    out["manual"] = False
    if manual and len(out):
        entered = out["start"].map(lambda t: manual.get(int(t.timestamp())))
        hit = entered.notna()
        out.loc[hit, "cost"] = entered[hit].astype(float)
        out.loc[hit, "cost_cheapest"] = out.loc[hit, "cost"]
        out.loc[hit, "saving"] = 0.0
        out.loc[hit, "fee"] = 0.0
        out.loc[hit, "price_per_kwh"] = out.loc[hit, "cost"] / out.loc[hit, "kwh_from_power"].where(
            out["kwh_from_power"] > 0
        )
        out.loc[hit, "manual"] = True
    return out


def _epoch(df: pd.DataFrame, col: str) -> pd.Series:
    """`<col>.seconds` (epoch, flattened by json_normalize) as UTC datetimes; NaT if absent."""
    name = f"{col}.seconds"
    if name not in df:
        return pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns, UTC]")
    return pd.to_datetime(pd.to_numeric(df[name], errors="coerce"), unit="s", utc=True).astype("datetime64[ns, UTC]")


def air_quality(pre: pd.DataFrame) -> pd.DataFrame:
    """Cabin air readings from `preCleaning` snapshots: time (UTC), aqi, pm25, last_cycle, cycle_valid.

    The API does not document the index scale or the PM2.5 unit."""
    cols = ["time", "aqi", "pm25", "last_cycle", "cycle_valid"]
    if pre.empty or "measuredAirQualityIndex" not in pre:
        return pd.DataFrame(columns=cols)
    event = pre["time"].dt.tz_convert("UTC").astype("datetime64[ns, UTC]")
    out = pd.DataFrame(
        {
            "time": _epoch(pre, "measurementDate").fillna(event),
            "aqi": pd.to_numeric(pre["measuredAirQualityIndex"], errors="coerce"),
            "pm25": numeric(pre, "measuredParticulateMatter25"),
            "last_cycle": _epoch(pre, "lastCycleCompleted"),
            "cycle_valid": pre.get("lastCycleValid"),
        }
    )
    out = out.dropna(subset=["aqi", "pm25"], how="all").drop_duplicates("time")
    return out.sort_values("time").reset_index(drop=True)[cols]


def air_daily(air: pd.DataFrame, tz: dt.tzinfo | str | None = None) -> pd.DataFrame:
    """Per local day: mean/max index, min/mean/max PM2.5, and number of readings."""
    cols = ["date", "aqi_avg", "aqi_max", "pm25_min", "pm25_avg", "pm25_max", "readings"]
    if air.empty:
        return pd.DataFrame(columns=cols)
    day = air["time"].dt.tz_convert(tz).dt.date if tz else air["time"].dt.date
    g = air.assign(date=day).groupby("date")
    out = g.agg(
        aqi_avg=("aqi", "mean"),
        aqi_max=("aqi", "max"),
        pm25_min=("pm25", "min"),
        pm25_avg=("pm25", "mean"),
        pm25_max=("pm25", "max"),
        readings=("aqi", "size"),
    ).reset_index()
    return out[cols]


def cleaning_cycles(air: pd.DataFrame) -> pd.DataFrame:
    """Completed pre-cleaning cycles (distinct `lastCycleCompleted` values), newest first."""
    if air.empty or air["last_cycle"].isna().all():
        return pd.DataFrame(columns=["completed", "valid"])
    c = air.dropna(subset=["last_cycle"]).groupby("last_cycle", as_index=False)[["cycle_valid"]].last()
    return (
        c.rename(columns={"last_cycle": "completed", "cycle_valid": "valid"})
        .sort_values("completed", ascending=False)
        .reset_index(drop=True)
    )
