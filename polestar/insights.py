"""Higher-level figures built on derive.py output: range, capacity, costs, daily states.

All of these are estimates from sparse, event-driven snapshots."""

from datetime import tzinfo
from typing import TypedDict

import pandas as pd

DRIVING_MODES = {"USAGE_MODE_DRIVING", "USAGE_MODE_ACTIVE", "USAGE_MODE_ENGINE_ON"}


class RealRange(TypedDict):
    km_per_pct: float
    range_100_km: float
    trips: int  # trips the estimate is based on


MAX_DRIVING_HOURS = 12  # longer driving spans usually mean a missed stop event / telemetry gap


def availability_states(availability: pd.DataFrame | None) -> pd.DataFrame:
    """Classify each availability snapshot as Driving, Parked, or Unknown, sorted by time.

    Explicit `usageMode` takes precedence over `availabilityStatus` (cars can report
    `AVAILABILITY_STATUS_AVAILABLE` alongside `USAGE_MODE_DRIVING`). When `usageMode` is
    absent or unspecified, `UNAVAILABLE_REASON_CAR_IN_USE` indicates Driving,
    `AVAILABILITY_STATUS_AVAILABLE` indicates Parked, and offline/inconclusive rows are Unknown."""
    if availability is None or availability.empty:
        return pd.DataFrame(columns=["time", "state"])
    a = availability.sort_values("time")
    states = []
    for _, row in a.iterrows():
        mode, status, reason = row.get("usageMode"), row.get("availabilityStatus"), row.get("unavailableReason")
        if pd.notna(mode) and mode != "USAGE_MODE_UNSPECIFIED":
            states.append("Driving" if mode in DRIVING_MODES else "Parked")
        elif pd.notna(reason) and reason == "UNAVAILABLE_REASON_CAR_IN_USE":
            states.append("Driving")
        elif pd.notna(status) and status == "AVAILABILITY_STATUS_AVAILABLE":
            states.append("Parked")
        else:
            states.append("Unknown")
    return pd.DataFrame({"time": a["time"].to_numpy(), "state": states})


def real_range(trips: pd.DataFrame, min_soc_drop: float = 2) -> RealRange | None:
    """Measured range: km driven per % of SoC, extrapolated to 100 %. None if no usable trips."""
    if trips.empty:
        return None
    t = trips.dropna(subset=["soc_start", "soc_end", "km"])
    if "kwh" in t:
        t = t.dropna(subset=["kwh"])
    t = t[(t["soc_start"] - t["soc_end"]) >= min_soc_drop]
    if t.empty:
        return None
    km_per_pct = t["km"].sum() / (t["soc_start"] - t["soc_end"]).sum()
    return {"km_per_pct": km_per_pct, "range_100_km": km_per_pct * 100, "trips": len(t)}


def capacity_trend(sessions: pd.DataFrame, min_delta: float = 10) -> pd.DataFrame:
    """Energy drawn per charge session scaled to 100 % SoC (kWh), for sessions that added >= min_delta %.

    Measured at the charger side, so it includes charging losses and overestimates usable capacity."""
    cols = ["start", "soc_start", "soc_end", "kwh_from_power", "capacity_kwh"]
    if sessions.empty:
        return pd.DataFrame(columns=cols)
    s = sessions.copy()
    delta = s["soc_end"] - s["soc_start"]
    s = s[delta >= min_delta]
    s["capacity_kwh"] = s["kwh_from_power"] / ((s["soc_end"] - s["soc_start"]) / 100)
    return s[cols].reset_index(drop=True)


def monthly(
    sessions: pd.DataFrame, trips: pd.DataFrame, g_per_kwh: float | None = None, tz: tzinfo | str | None = None
) -> pd.DataFrame:
    """Per month: km, kWh charged, cost, sessions, cost per 100 km (and CO2 if a grid factor is given)."""
    cols = ["month", "km", "kwh", "cost", "sessions", "cost_per_100km"]
    if g_per_kwh is not None:
        cols += ["co2_kg", "co2_g_per_km"]

    def month(times: pd.Series) -> pd.Series:
        t = times.dt.tz_convert(tz) if tz else times
        return t.dt.strftime("%Y-%m")

    s = pd.DataFrame(columns=["month", "kwh", "cost", "sessions"])
    if not sessions.empty:
        g = sessions.assign(month=month(sessions["start"])).groupby("month")
        s = g.agg(
            kwh=("kwh_from_power", "sum"), cost=("cost", lambda c: c.sum(min_count=1)), sessions=("start", "size")
        ).reset_index()
    k = pd.DataFrame(columns=["month", "km"])
    if not trips.empty:
        k = trips.assign(month=month(trips["start"])).groupby("month", as_index=False)["km"].sum()
    out = s.merge(k, on="month", how="outer").sort_values("month").reset_index(drop=True)
    if out.empty:
        return pd.DataFrame(columns=cols)
    km = out["km"].where(out["km"] > 0)
    out["cost_per_100km"] = out["cost"] / km * 100
    if g_per_kwh is not None:
        out["co2_kg"] = out["kwh"] * g_per_kwh / 1000
        out["co2_g_per_km"] = out["co2_kg"] * 1000 / km
    return out[cols]


def state_segments(availability: pd.DataFrame | None, sessions: pd.DataFrame, now: pd.Timestamp) -> pd.DataFrame:
    """Time spans of Driving / Parked (from availability events) and Charging (from sessions).

    Unknown/inconclusive rows end any preceding Driving or Parked span without emitting a state.
    Driving spans are clamped at the start of a charging session and dropped if longer than
    MAX_DRIVING_HOURS."""
    rows = []
    charge_starts = sorted(sessions["start"]) if not sessions.empty else []
    a = availability_states(availability)
    times, states = list(a["time"]), list(a["state"])
    for i, (t, state) in enumerate(zip(times, states, strict=True)):
        if state == "Unknown":
            continue
        end = times[i + 1] if i + 1 < len(times) else now
        if state == "Driving":
            end = min([end] + [c for c in charge_starts if t < c < end])
        if end > t:
            rows.append((t, end, state))
    for _, s in sessions.iterrows():
        rows.append((s["start"], s["end"], "Charging"))
    df = pd.DataFrame(rows, columns=["start", "end", "state"])
    if df.empty:
        return df
    df = df.sort_values(["state", "start"]).reset_index(drop=True)
    # merge back-to-back segments of the same state
    run = ((df["state"] != df["state"].shift()) | (df["start"] > df["end"].shift())).cumsum()
    out = (
        df.groupby(run).agg(start=("start", "min"), end=("end", "max"), state=("state", "first")).reset_index(drop=True)
    )
    too_long = (out["state"] == "Driving") & ((out["end"] - out["start"]) > pd.Timedelta(hours=MAX_DRIVING_HOURS))
    return out[~too_long].reset_index(drop=True)


def activity_grid(segments: pd.DataFrame, tz: tzinfo | str) -> pd.DataFrame:
    """Minutes of Driving and Charging per local date and hour.

    Columns: date, hour, state, minutes, span_minutes, span_start, span_end.
    Parked time is left out, so a parked car leaves no cell. An hour with both states keeps the one with more minutes;
    span_* describe the longest drive or charge that touches the cell, so a tooltip can show its full length."""
    cols = ["date", "hour", "state", "minutes", "span_minutes", "span_start", "span_end"]
    rows = []
    for _, s in segments[segments["state"] != "Parked"].iterrows():
        # floor and step in UTC so DST fall-back hours never hit ambiguous local timestamps
        start, end = s["start"].tz_convert("UTC"), s["end"].tz_convert("UTC")
        span = (end - start).total_seconds() / 60
        cur = start.floor("h")
        while cur < end:
            nxt = cur + pd.Timedelta(hours=1)
            minutes = (min(end, nxt) - max(start, cur)).total_seconds() / 60
            if minutes > 0:
                local = cur.tz_convert(tz)
                rows.append(
                    (local.date(), local.hour, s["state"], minutes, span, start.tz_convert(tz), end.tz_convert(tz))
                )
            cur = nxt
    if not rows:
        return pd.DataFrame(columns=cols)
    raw = pd.DataFrame(rows, columns=cols)
    key = ["date", "hour", "state"]
    longest = raw.sort_values("span_minutes", ascending=False).drop_duplicates(key)
    df = raw.groupby(key, as_index=False)["minutes"].sum().merge(longest.drop(columns="minutes"), on=key)
    return (
        df.sort_values("minutes", ascending=False)
        .drop_duplicates(["date", "hour"])
        .sort_values(["date", "hour"])
        .reset_index(drop=True)[cols]
    )
