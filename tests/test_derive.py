import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from polestar import derive


def ts(*minutes: float) -> pd.DatetimeIndex:
    return pd.to_datetime(["2026-01-01 08:00"], utc=True).repeat(len(minutes)) + pd.to_timedelta(minutes, unit="min")


def odo(minutes: list[float], meters: list[float]) -> pd.DataFrame:
    return pd.DataFrame({"time": ts(*minutes), "odometerMeters": meters})


def bat(
    minutes: list[float], soc: list[float], status: list[str] | None = None, watts: list[float] | None = None
) -> pd.DataFrame:
    n = len(minutes)
    return pd.DataFrame(
        {
            "time": ts(*minutes),
            "batteryChargeLevelPercentage": soc,
            "chargingStatusV2": status or ["CHARGING_STATUS_V2_IDLE"] * n,
            "chargingPowerWatts": watts or [0] * n,
            "chargingType": ["CHARGING_TYPE_AC" if w else "CHARGING_TYPE_NONE" for w in (watts or [0] * n)],
        }
    )


def test_trips_split_on_gap_and_compute_distance_and_energy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(derive, "BATTERY_KWH", 80)
    # parked 100km; drives 10 km over 20 min; long gap; drives 5 km
    o = odo([0, 5, 10, 20, 200, 210], [100_000, 105_000, 108_000, 110_000, 110_000, 115_000])
    b = bat([0, 25, 205, 215], [80, 78, 78, 77])
    t = derive.trips(o, b)
    assert len(t) == 2
    assert t.loc[0, "km"] == 10 and t.loc[0, "minutes"] == 20
    assert t.loc[0, "avg_kmh"] == 30
    assert t.loc[0, "kwh"] == (80 - 78) / 100 * 80
    assert t.loc[1, "km"] == 5


def test_trips_empty() -> None:
    assert derive.trips(pd.DataFrame(), pd.DataFrame()).empty


def test_charge_session_energy_and_peak() -> None:
    b = bat(
        [0, 60, 120, 180, 600],
        [50, 50, 60, 70, 70],
        [
            "CHARGING_STATUS_V2_IDLE",
            "CHARGING_STATUS_V2_CHARGING",
            "CHARGING_STATUS_V2_CHARGING",
            "CHARGING_STATUS_V2_CHARGING",
            "CHARGING_STATUS_V2_DONE",
        ],
        [0, 7000, 7000, 3000, 0],
    )
    s = derive.charge_sessions(b)
    assert len(s) == 1
    r = s.iloc[0]
    assert r["peak_kw"] == 7
    assert r["soc_start"] == 50 and r["soc_end"] == 70
    assert r["type"] == "AC"
    assert r["minutes"] == 120
    assert abs(r["kwh_from_power"] - (7 + 5)) < 1e-6  # trapezoid: 60-120 @7kW, 120-180 avg(7,3)


def test_charge_session_without_power_readings_has_no_power_energy() -> None:
    ch, idle = "CHARGING_STATUS_V2_CHARGING", "CHARGING_STATUS_V2_IDLE"
    b = bat([0, 60, 120], [50, 55, 60], [idle, ch, idle]).drop(columns="chargingPowerWatts")
    s = derive.charge_sessions(b)
    assert len(s) == 1 and s["kwh_from_power"].iloc[0] == 0 and s["peak_kw"].iloc[0] == 0


def test_two_sessions_split_by_idle() -> None:
    st = [
        "CHARGING_STATUS_V2_CHARGING",
        "CHARGING_STATUS_V2_IDLE",
        "CHARGING_STATUS_V2_CHARGING",
        "CHARGING_STATUS_V2_CHARGING",
    ]
    s = derive.charge_sessions(bat([0, 30, 60, 90], [10, 12, 12, 15], st, [5000, 0, 5000, 5000]))
    assert len(s) == 2


def test_idle_drain_excludes_trips_and_charging() -> None:
    b = bat([0, 60, 120, 180], [80, 79, 75, 74])
    trip = pd.DataFrame({"start": ts(70), "end": ts(110)})
    d = derive.idle_drain(b, trip)
    # 80->79 parked (1); 79->75 overlaps the trip (ignored); 75->74 parked (1)
    assert d["soc_lost_pct"].tolist() == [2]


def test_idle_drain_buckets_dates_in_given_tz() -> None:
    b = bat([15 * 60, 15 * 60 + 30], [80, 78])  # 23:00–23:30 UTC = 00:00–00:30 Europe/Paris
    empty = pd.DataFrame(columns=["start", "end"])
    assert derive.idle_drain(b, empty)["date"].tolist() == [dt.date(2026, 1, 1)]
    paris = derive.idle_drain(b, empty, tz=ZoneInfo("Europe/Paris"))
    assert paris["date"].tolist() == [dt.date(2026, 1, 2)] and paris["soc_lost_pct"].tolist() == [2]


CFG = {
    "interval": 300,
    "interval_active": 60,
    "default_price": None,
    "locations": [
        {"name": "Home", "lat": 50.0, "lon": 3.0, "radius_m": 100, "price_per_kwh": 0.0},
        {"name": "Work", "lat": 50.1, "lon": 3.1, "radius_m": 150, "price_per_kwh": 0.2},
    ],
}


def test_price_sessions_matches_location_at_session_start() -> None:
    sessions = pd.DataFrame({"start": ts(100, 500, 900), "kwh_from_power": [10.0, 10.0, 10.0]})
    loc = pd.DataFrame(
        {
            "time": ts(0, 400, 800),
            "coordinate.latitude": [50.0, 50.1, 51.0],
            "coordinate.longitude": [3.0, 3.1, 4.0],
        }
    )
    out = derive.price_sessions(sessions, loc, CFG)
    assert out["location"].tolist()[:2] == ["Home", "Work"]
    assert pd.isna(out["location"].iloc[2])
    assert out["cost"].iloc[:2].tolist() == [0.0, 2.0]
    assert pd.isna(out["cost"].iloc[2])  # unknown place, no default price


def test_price_sessions_without_location_data() -> None:
    s = pd.DataFrame({"start": ts(0), "kwh_from_power": [5.0]})
    out = derive.price_sessions(s, pd.DataFrame(), {**CFG, "default_price": 0.3})
    assert out["cost"].iloc[0] == 1.5


def test_asof_accepts_local_timezone_times() -> None:
    loc = pd.DataFrame({"time": ts(0, 400), "coordinate.latitude": [1.0, 2.0], "coordinate.longitude": [1.0, 2.0]})
    loc["time"] = loc["time"].dt.tz_convert("Europe/Paris").astype("datetime64[us, Europe/Paris]")
    s = pd.DataFrame({"start": ts(500), "kwh_from_power": [1.0]})
    out = derive.price_sessions(
        s, loc, {**CFG, "locations": [{"name": "X", "lat": 2.0, "lon": 2.0, "radius_m": 50, "price_per_kwh": 1.0}]}
    )
    assert out["location"].iloc[0] == "X"


def pre(minutes: list[float], aqi: list[float], pm: list[float], cycle_s: list[float] | None = None) -> pd.DataFrame:
    df = pd.DataFrame(
        {
            "time": ts(*minutes),
            "measuredAirQualityIndex": aqi,
            "measuredParticulateMatter25": pm,
            "lastCycleValid": [True] * len(minutes),
        }
    )
    if cycle_s is not None:
        df["lastCycleCompleted.seconds"] = [str(s) for s in cycle_s]
    return df


def test_air_quality_daily_and_cycles() -> None:
    p = pre([0, 60, 1500], [2, 4, 3], [2, 6, 5], cycle_s=[1_000_000, 1_000_000, 1_090_000])
    a = derive.air_quality(p)
    assert a["aqi"].tolist() == [2, 4, 3]
    d = derive.air_daily(a)
    assert d["readings"].tolist() == [2, 1]  # two readings day 1, one day 2
    assert d.loc[0, "aqi_avg"] == 3 and d.loc[0, "pm25_max"] == 6 and d.loc[0, "pm25_min"] == 2
    c = derive.cleaning_cycles(a)
    assert len(c) == 2 and c["completed"].iloc[0] > c["completed"].iloc[1]


def test_air_quality_empty_and_missing_columns() -> None:
    assert derive.air_quality(pd.DataFrame()).empty
    assert derive.air_daily(derive.air_quality(pd.DataFrame())).empty
    assert derive.cleaning_cycles(derive.air_quality(pd.DataFrame())).empty


def test_session_started_before_tracking_is_partial() -> None:
    ch, idle = "CHARGING_STATUS_V2_CHARGING", "CHARGING_STATUS_V2_IDLE"
    first_is_charging = derive.charge_sessions(bat([0, 30], [50, 52], [ch, ch], [4000, 4000]))
    assert first_is_charging["partial"].tolist() == [True]
    observed_start = derive.charge_sessions(bat([0, 30, 60], [50, 50, 52], [idle, ch, ch], [0, 4000, 4000]))
    assert observed_start["partial"].tolist() == [False]
    after_gap = derive.charge_sessions(bat([0, 600], [50, 60], [idle, ch], [0, 4000]))  # 10 h of silence
    assert after_gap["partial"].tolist() == [True]


def avail(minutes: list[float], modes: list[str]) -> pd.DataFrame:
    return pd.DataFrame({"time": ts(*minutes), "usageMode": modes})


DRIVE, STOP = "USAGE_MODE_DRIVING", "USAGE_MODE_INACTIVE"


def test_trip_from_driving_window_with_start_and_end_odometer_only(monkeypatch: pytest.MonkeyPatch) -> None:
    # What the car really sends: one odometer event at drive start, one at the end (22 min apart),
    # the end reading arriving just before the mode change.
    monkeypatch.setattr(derive, "BATTERY_KWH", 80)
    o = odo([0, 21.9], [6_210_700, 6_229_100])
    a = avail([0, 22], [DRIVE, STOP])
    b = bat([0, 25], [80, 78])
    t = derive.trips(o, b, availability=a)
    assert len(t) == 1
    assert abs(t["km"].iloc[0] - 18.4) < 1e-9 and t["minutes"].iloc[0] == 22
    assert abs(t["avg_kmh"].iloc[0] - 18.4 / 22 * 60) < 1e-9
    assert t.loc[0, "soc_start"] == 80 and t.loc[0, "soc_end"] == 78


def test_each_driving_window_is_its_own_trip_even_after_a_short_stop() -> None:
    o = odo([0, 21.9, 24, 39.9], [100_000, 118_400, 118_400, 130_000])
    t = derive.trips(o, bat([0], [80]), availability=avail([0, 22, 24, 40], [DRIVE, STOP, DRIVE, STOP]))
    assert len(t) == 2 and t["km"].round(1).tolist() == [18.4, 11.6] and t["minutes"].tolist() == [22, 16]


def test_avg_consumption_ignores_trips_without_energy_estimate() -> None:
    t = pd.DataFrame({"km": [10.0, 20.0, 5.0], "kwh": [1.5, 3.0, float("nan")]})
    assert abs(derive.avg_consumption(t) - 15.0) < 1e-9  # 4.5 kWh over the 30 km that have an estimate
    assert pd.isna(derive.avg_consumption(pd.DataFrame({"km": [5.0], "kwh": [float("nan")]})))
    assert pd.isna(derive.avg_consumption(pd.DataFrame(columns=["km", "kwh"])))


def test_open_window_and_stationary_window_make_no_trip() -> None:
    o = odo([0], [100_000])
    assert derive.trips(o, bat([0], [80]), availability=avail([0], [DRIVE])).empty  # still driving
    o2 = odo([0, 20], [100_000, 100_000])
    assert derive.trips(o2, bat([0], [80]), availability=avail([0, 20], [DRIVE, STOP])).empty  # did not move


def test_trips_fall_back_to_odometer_without_usage_mode() -> None:
    o = odo([0, 5, 10], [100_000, 105_000, 110_000])
    for a in (None, pd.DataFrame()):
        t = derive.trips(o, bat([0], [80]), availability=a)
        assert len(t) == 1 and t.loc[0, "km"] == 10.0


def test_trip_soc_end_uses_last_reading_when_none_follows() -> None:
    o = odo([0, 21.9], [100_000, 118_400])
    t = derive.trips(
        o, bat([0, 20], [80, 78]), availability=avail([0, 22], [DRIVE, STOP])
    )  # no battery event after 22 min
    assert t.loc[0, "soc_end"] == 78 and pd.notna(t.loc[0, "kwh"])


def test_end_odometer_never_reaches_into_the_next_drive() -> None:
    # real pattern: the second leg ends only 5 minutes after the first, inside the 10-minute tolerance
    o = odo([0, 21.9, 24, 29.9], [100_000, 118_400, 118_400, 119_100])
    t = derive.trips(o, bat([0, 40], [83, 79]), availability=avail([0, 22, 24, 30], [DRIVE, STOP, DRIVE, STOP]))
    assert t["km"].round(1).tolist() == [18.4, 0.7]


def test_very_short_trips_get_no_energy_estimate() -> None:
    o = odo([0, 5], [100_000, 100_700])
    t = derive.trips(o, bat([0, 10], [80, 80]), availability=avail([0, 5], [DRIVE, STOP]))
    assert len(t) == 1 and pd.isna(t.loc[0, "kwh"]) and pd.isna(t.loc[0, "kwh_per_100km"])


def test_battery_kwh_argument_scales_energy_without_touching_the_module_default() -> None:
    default = derive.BATTERY_KWH
    o, b = odo([0, 5, 10], [100_000, 105_000, 110_000]), bat([0, 12], [80, 70])
    a = derive.trips(o, b, battery_kwh=100)
    base = derive.trips(o, b, battery_kwh=50)
    assert a["kwh"].iloc[0] == 2 * base["kwh"].iloc[0]
    assert derive.BATTERY_KWH == default


def test_battery_kwh_reads_toml_and_env_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    o = pd.DataFrame({"time": ts(0, 10), "odometerMeters": [0, 10_000]})
    b = pd.DataFrame({"time": ts(0, 10), "batteryChargeLevelPercentage": [80, 70]})
    cfg = tmp_path / "c.toml"
    cfg.write_text("battery_kwh = 60\n")
    monkeypatch.setattr(derive, "BATTERY_KWH", 78.0)
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    monkeypatch.delenv("BATTERY_KWH", raising=False)
    assert derive.trips(o, b).loc[0, "kwh"] == pytest.approx(6.0)

    monkeypatch.setenv("BATTERY_KWH", "100")
    assert derive.trips(o, b).loc[0, "kwh"] == pytest.approx(10.0)


def test_odometer_fallback_keeps_first_moving_reading_after_gap() -> None:
    b = bat([0], [80])
    single = derive.trips(odo([0, 60], [100_000, 115_000]), b)
    assert single["km"].tolist() == [15.0] and single["minutes"].tolist() == [60]
    split = derive.trips(odo([0, 5, 10, 60, 65], [100_000, 105_000, 110_000, 115_000, 120_000]), b)
    assert split["km"].tolist() == [10.0, 10.0] and split["minutes"].tolist() == [10, 55]


def test_load_isolates_vins_and_uses_snapshots_ts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from polestar import collect

    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.toml"))
    monkeypatch.delenv("POLESTAR_VIN", raising=False)
    db = collect.connect(str(tmp_path / "t.db"))
    assert derive.load(db, "battery").empty

    vin_a, vin_b = "TESTVINA000000001", "TESTVINB000000002"
    collect.store(
        db, vin_a, "battery", {"timestamp": {"seconds": 100}, "metaEventId": "a1", "batteryChargeLevelPercentage": 80}
    )
    collect.store(
        db, vin_b, "battery", {"timestamp": {"seconds": 200}, "metaEventId": "b1", "batteryChargeLevelPercentage": 40}
    )
    db.commit()

    assert derive.load(db, "battery")["batteryChargeLevelPercentage"].tolist() == [80]
    assert derive.load(db, "battery", vin=vin_b)["batteryChargeLevelPercentage"].tolist() == [40]
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[polestar]\nvin = "{vin_b}"\n')
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    assert derive.load(db, "battery")["batteryChargeLevelPercentage"].tolist() == [40]
    monkeypatch.setenv("POLESTAR_VIN", vin_a)
    assert derive.load(db, "battery")["batteryChargeLevelPercentage"].tolist() == [80]

    plan = " ".join(
        r[3]
        for r in db.execute(
            "EXPLAIN QUERY PLAN SELECT ts, payload FROM snapshots WHERE vin = ? AND domain = ? ORDER BY ts",
            (vin_a, "battery"),
        )
    )
    assert "snapshots_ts" in plan and "TEMP B-TREE" not in plan


def test_derive_all_initializes_empty_db(tmp_path: Path) -> None:
    t, s = derive.derive_all(str(tmp_path / "new" / "t.db"))
    assert t.empty and s.empty


def test_trip_soc_end_ignores_charging_and_respects_bounds() -> None:
    ch, idle, done = "CHARGING_STATUS_V2_CHARGING", "CHARGING_STATUS_V2_IDLE", "CHARGING_STATUS_V2_DONE"
    o, a = odo([0, 20], [100_000, 120_000]), avail([0, 20], [DRIVE, STOP])
    plugged_soon = derive.trips(o, bat([0, 20 - 1 / 6, 35, 70], [70, 65, 66, 85], [idle, idle, ch, ch]), availability=a)
    assert (
        plugged_soon.loc[0, "soc_start"] == 70
        and plugged_soon.loc[0, "soc_end"] == 65
        and plugged_soon["kwh"].iloc[0] > 0
    )
    idle_before_charge = derive.trips(o, bat([0, 15, 22, 35], [70, 66, 65, 80], [idle, idle, idle, ch]), availability=a)
    assert idle_before_charge.loc[0, "soc_end"] == 65
    charge_blocks_done = derive.trips(o, bat([0, 10, 23, 28], [70, 65, 67, 85], [idle, idle, ch, done]), availability=a)
    assert charge_blocks_done.loc[0, "soc_end"] == 65
    b = bat([0, 12, 25, 42], [70, 65, 64, 60])
    b["time"] = b["time"].dt.tz_convert("Europe/Paris").astype("datetime64[us, Europe/Paris]")
    two_legs = derive.trips(
        odo([0, 20, 24, 40], [100_000, 120_000, 120_000, 130_000]),
        b,
        availability=avail([0, 20, 24, 40], [DRIVE, STOP, DRIVE, STOP]),
    )
    assert two_legs["soc_end"].tolist() == [65.0, 60.0]


def test_charging_between_soc_readings_blanks_energy_but_keeps_trip() -> None:
    ch, idle = "CHARGING_STATUS_V2_CHARGING", "CHARGING_STATUS_V2_IDLE"
    # 6-hour bridged window with a charging session in the middle and a net SoC drop at the ends
    o, a = odo([0, 360], [100_000, 180_000]), avail([0, 360], [DRIVE, STOP])
    by_status = derive.trips(o, bat([0, 120, 180, 360], [70, 50, 80, 65], [idle, ch, ch, idle]), availability=a)
    assert len(by_status) == 1 and by_status.loc[0, "km"] == 80.0
    assert by_status.loc[0, "soc_start"] == 70 and by_status.loc[0, "soc_end"] == 65
    assert pd.isna(by_status.loc[0, "kwh"]) and pd.isna(by_status.loc[0, "kwh_per_100km"])
    assert pd.isna(derive.avg_consumption(by_status))

    # Same case detected only by positive chargingPowerWatts
    by_watts = derive.trips(o, bat([0, 120, 360], [70, 60, 65], [idle, idle, idle], [0, 11000, 0]), availability=a)
    assert len(by_watts) == 1 and pd.isna(by_watts.loc[0, "kwh"])

    # soc_start itself came from a mid-charge reading shortly before the drive started
    pre_drive = derive.trips(
        odo([10, 30], [100_000, 120_000]),
        bat([0, 30], [60, 62], [ch, idle], [7000, 0]),
        availability=avail([10, 30], [DRIVE, STOP]),
    )
    assert len(pre_drive) == 1 and pre_drive.loc[0, "km"] == 20.0
    assert pd.isna(pre_drive.loc[0, "kwh"]) and pd.isna(pre_drive.loc[0, "kwh_per_100km"])


def test_same_battery_reading_at_both_ends_blanks_energy() -> None:
    o, a = odo([0, 20], [100_000, 115_000]), avail([0, 20], [DRIVE, STOP])
    t = derive.trips(o, bat([0], [80]), availability=a)
    assert len(t) == 1 and t.loc[0, "km"] == 15.0
    assert pd.isna(t.loc[0, "kwh"]) and pd.isna(t.loc[0, "kwh_per_100km"])


def test_long_bridged_driving_window_blanks_energy_but_keeps_trip() -> None:
    mins = 13_253  # ~9.2 days, like a missed end-of-drive event
    o, a = odo([0, mins], [100_000, 431_900]), avail([0, mins], [DRIVE, STOP])
    t = derive.trips(o, bat([0, mins], [70, 65]), availability=a)
    assert len(t) == 1 and abs(t["km"].iloc[0] - 331.9) < 1e-9
    assert pd.isna(t.loc[0, "kwh"]) and pd.isna(t.loc[0, "kwh_per_100km"])


def test_soc_gain_cap_blocks_unrecorded_charge_but_allows_downhill_regen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(derive, "BATTERY_KWH", 80)
    o, a = odo([0, 60], [100_000, 120_000]), avail([0, 60], [DRIVE, STOP])
    unrecorded = derive.trips(o, bat([0, 60], [70, 85]), availability=a)
    assert len(unrecorded) == 1 and unrecorded.loc[0, "km"] == 20.0
    assert pd.isna(unrecorded.loc[0, "kwh"]) and pd.isna(unrecorded.loc[0, "kwh_per_100km"])

    downhill = derive.trips(
        odo([0, 25], [100_000, 120_000]), bat([0, 25], [60, 65]), availability=avail([0, 25], [DRIVE, STOP])
    )
    assert len(downhill) == 1 and abs(downhill["kwh"].iloc[0] - (-4.0)) < 1e-9
    assert abs(downhill["kwh_per_100km"].iloc[0] - (-20.0)) < 1e-9


def test_driving_window_closes_on_non_driving_availability_without_usage_mode() -> None:
    # sparse pattern: a drive, then NO_INTERNET / AVAILABLE events without usageMode, days before ABANDONED
    a = pd.DataFrame(
        {
            "time": ts(0, 45, 70, 5000),
            "usageMode": [DRIVE, None, None, "USAGE_MODE_ABANDONED"],
            "availabilityStatus": [
                "AVAILABILITY_STATUS_UNAVAILABLE",
                "AVAILABILITY_STATUS_UNAVAILABLE",
                "AVAILABILITY_STATUS_AVAILABLE",
                "AVAILABILITY_STATUS_AVAILABLE",
            ],
            "unavailableReason": ["UNAVAILABLE_REASON_CAR_IN_USE", "UNAVAILABLE_REASON_NO_INTERNET", None, None],
        }
    )
    t = derive.trips(odo([0, 30, 5000], [100_000, 120_000, 450_000]), bat([0, 45], [70, 66]), availability=a)
    assert len(t) == 1 and t.loc[0, "km"] == 20.0 and t.loc[0, "minutes"] == 45.0

    # an AVAILABLE row without usageMode ends the drive too
    a2 = pd.DataFrame(
        {"time": ts(0, 25), "usageMode": [DRIVE, None], "availabilityStatus": ["AVAILABILITY_STATUS_AVAILABLE"] * 2}
    )
    t2 = derive.trips(odo([0, 24], [100_000, 112_000]), bat([0, 25], [80, 77]), availability=a2)
    assert len(t2) == 1 and t2.loc[0, "km"] == 12.0 and t2.loc[0, "minutes"] == 25.0
