import pandas as pd

from polestar import insights
from tests.test_derive import ts


def test_real_range() -> None:
    trips = pd.DataFrame({"km": [30.0, 10.0, 5.0], "soc_start": [80, 70, 60], "soc_end": [75, 68, 60]})
    r = insights.real_range(trips)  # third trip drops 0 %: ignored
    assert r is not None
    assert r["trips"] == 2
    assert abs(r["km_per_pct"] - 40 / 7) < 1e-9 and abs(r["range_100_km"] - 4000 / 7) < 1e-9
    assert insights.real_range(pd.DataFrame()) is None

    with_invalid = trips.assign(kwh=[4.0, 1.6, float("nan")])
    with_invalid.loc[0, "kwh"] = float("nan")
    r2 = insights.real_range(with_invalid)
    assert r2 is not None and r2["trips"] == 1 and abs(r2["km_per_pct"] - 5.0) < 1e-9


def test_capacity_trend_filters_small_sessions() -> None:
    s = pd.DataFrame({"start": ts(0, 100), "soc_start": [50, 50], "soc_end": [60, 52], "kwh_from_power": [8.0, 1.5]})
    c = insights.capacity_trend(s)
    assert len(c) == 1 and c.loc[0, "capacity_kwh"] == 80.0


def test_monthly_cost_per_100km_and_co2() -> None:
    s = pd.DataFrame({"start": ts(0, 60), "kwh_from_power": [10.0, 10.0], "cost": [2.0, 3.0]})
    t = pd.DataFrame({"start": ts(30), "km": [100.0]})
    m = insights.monthly(s, t, g_per_kwh=50)
    assert m.loc[0, "kwh"] == 20 and m.loc[0, "cost"] == 5 and m.loc[0, "sessions"] == 2
    assert m.loc[0, "cost_per_100km"] == 5.0
    assert m.loc[0, "co2_kg"] == 1.0 and m.loc[0, "co2_g_per_km"] == 10.0


def test_monthly_unpriced_and_no_km() -> None:
    s = pd.DataFrame({"start": ts(0), "kwh_from_power": [10.0], "cost": [float("nan")]})
    m = insights.monthly(s, pd.DataFrame())
    assert pd.isna(m.loc[0, "cost"]) and pd.isna(m.loc[0, "cost_per_100km"])
    assert insights.monthly(pd.DataFrame(), pd.DataFrame()).empty


def test_state_segments_merge_and_charging() -> None:
    a = pd.DataFrame(
        {
            "time": ts(0, 10, 20, 40),
            "usageMode": ["USAGE_MODE_INACTIVE", "USAGE_MODE_ABANDONED", "USAGE_MODE_DRIVING", "USAGE_MODE_INACTIVE"],
        }
    )
    sess = pd.DataFrame({"start": ts(100), "end": ts(160)})
    seg = insights.state_segments(a, sess, ts(60)[0])
    by = seg.groupby("state").size().to_dict()
    assert by == {
        "Charging": 1,
        "Driving": 1,
        "Parked": 2,
    }  # the two parked events merge, then the last one is separate
    parked = seg[seg.state == "Parked"].sort_values("start")
    assert (parked["end"].iloc[0] - parked["start"].iloc[0]) == pd.Timedelta("20min")


def test_availability_states_classification() -> None:
    a = pd.DataFrame(
        {
            "time": ts(0, 10, 20, 30, 40, 50),
            "usageMode": ["USAGE_MODE_DRIVING", "USAGE_MODE_INACTIVE", None, None, None, "USAGE_MODE_UNSPECIFIED"],
            "availabilityStatus": [
                "AVAILABILITY_STATUS_AVAILABLE",
                "AVAILABILITY_STATUS_AVAILABLE",
                "AVAILABILITY_STATUS_UNAVAILABLE",
                "AVAILABILITY_STATUS_AVAILABLE",
                "AVAILABILITY_STATUS_UNAVAILABLE",
                "AVAILABILITY_STATUS_UNAVAILABLE",
            ],
            "unavailableReason": [
                None,
                None,
                "UNAVAILABLE_REASON_CAR_IN_USE",
                None,
                "UNAVAILABLE_REASON_NO_INTERNET",
                "UNAVAILABLE_REASON_POWER_SAVING_MODE",
            ],
        }
    )
    assert insights.availability_states(a)["state"].tolist() == [
        "Driving",
        "Parked",
        "Driving",
        "Parked",
        "Unknown",
        "Unknown",
    ]
    assert insights.availability_states(pd.DataFrame()).empty
    assert insights.availability_states(None).empty


def test_state_segments_closes_driving_on_available_or_offline_rows() -> None:
    a = pd.DataFrame(
        {
            "time": ts(0, 30, 60, 120, 180),
            "usageMode": ["USAGE_MODE_DRIVING", None, "USAGE_MODE_DRIVING", None, None],
            "availabilityStatus": [
                "AVAILABILITY_STATUS_UNAVAILABLE",
                "AVAILABILITY_STATUS_AVAILABLE",
                "AVAILABILITY_STATUS_UNAVAILABLE",
                "AVAILABILITY_STATUS_UNAVAILABLE",
                "AVAILABILITY_STATUS_AVAILABLE",
            ],
            "unavailableReason": [
                "UNAVAILABLE_REASON_CAR_IN_USE",
                None,
                "UNAVAILABLE_REASON_CAR_IN_USE",
                "UNAVAILABLE_REASON_NO_INTERNET",
                None,
            ],
        }
    )
    seg = insights.state_segments(a, pd.DataFrame(columns=["start", "end"]), ts(240)[0])
    driving = seg[seg["state"] == "Driving"].sort_values("start")
    assert list(driving["end"] - driving["start"]) == [pd.Timedelta("30min"), pd.Timedelta("60min")]
    parked = seg[seg["state"] == "Parked"].sort_values("start")
    assert list(parked["end"] - parked["start"]) == [pd.Timedelta("30min"), pd.Timedelta("60min")]


def test_state_segments_drops_long_driving_spans_and_clamps_at_charging() -> None:
    long_m = (insights.MAX_DRIVING_HOURS + 2) * 60
    a = pd.DataFrame(
        {
            "time": ts(0, long_m, long_m + 60, long_m + 120),
            "usageMode": ["USAGE_MODE_DRIVING", "USAGE_MODE_INACTIVE", "USAGE_MODE_DRIVING", "USAGE_MODE_DRIVING"],
        }
    )
    sess = pd.DataFrame({"start": ts(long_m + 90), "end": ts(long_m + 150)})
    # a closed drive over the limit is dropped, a long Parked span is kept, an open drive stops at the charge start
    seg = insights.state_segments(a, sess, ts(long_m * 3)[0])
    driving = seg[seg["state"] == "Driving"]
    assert len(driving) == 1
    assert driving.iloc[0]["start"] == ts(long_m + 60)[0] and driving.iloc[0]["end"] == ts(long_m + 90)[0]
    assert len(seg[seg["state"] == "Parked"]) == 1 and len(seg[seg["state"] == "Charging"]) == 1

    stale = pd.DataFrame({"time": ts(0), "usageMode": ["USAGE_MODE_DRIVING"]})  # never closed
    assert insights.state_segments(stale, pd.DataFrame(columns=["start", "end"]), ts(long_m)[0]).empty


def test_activity_grid_splits_hours_and_midnight_and_skips_parked() -> None:
    t = lambda s: pd.Timestamp(s, tz="UTC")
    seg = pd.DataFrame(
        {
            "start": [t("2026-05-11 21:50"), t("2026-05-12 08:00"), t("2026-05-12 10:10")],
            "end": [t("2026-05-11 22:20"), t("2026-05-12 10:00"), t("2026-05-12 10:40")],
            "state": ["Driving", "Parked", "Charging"],
        }
    )
    g = insights.activity_grid(seg, "Europe/Paris")  # UTC+2 in May: 23:50-00:20 local, spans midnight
    rows = {(str(r.date), r.hour, r.state): r.minutes for r in g.itertuples()}
    assert rows == {
        ("2026-05-11", 23, "Driving"): 10,
        ("2026-05-12", 0, "Driving"): 20,
        ("2026-05-12", 12, "Charging"): 30,
    }


def test_activity_grid_keeps_the_state_with_more_minutes_and_handles_empty() -> None:
    t = lambda s: pd.Timestamp(s, tz="UTC")
    seg = pd.DataFrame(
        {
            "start": [t("2026-05-12 10:00"), t("2026-05-12 10:40")],
            "end": [t("2026-05-12 10:40"), t("2026-05-12 10:50")],
            "state": ["Charging", "Driving"],
        }
    )
    assert insights.activity_grid(seg, "UTC")["state"].tolist() == ["Charging"]
    assert insights.activity_grid(seg.iloc[0:0], "UTC").empty


def test_activity_grid_dst_transitions() -> None:
    t = lambda s: pd.Timestamp(s, tz="UTC")
    seg = pd.DataFrame(
        {
            "start": [t("2026-03-29 00:30"), t("2026-10-25 00:30")],
            "end": [t("2026-03-29 02:15"), t("2026-10-25 01:15")],
            "state": ["Driving", "Driving"],
        }
    )
    g = insights.activity_grid(seg, "Europe/Paris")
    rows = {(str(r.date), r.hour, r.state): r.minutes for r in g.itertuples()}
    assert rows == {
        ("2026-03-29", 1, "Driving"): 30,
        ("2026-03-29", 3, "Driving"): 60,
        ("2026-03-29", 4, "Driving"): 15,
        ("2026-10-25", 2, "Driving"): 45,
    }


def test_activity_grid_carries_the_full_span_of_each_drive() -> None:
    t = lambda s: pd.Timestamp(s, tz="UTC")
    seg = pd.DataFrame(
        {
            "start": [t("2026-05-12 10:15"), t("2026-05-12 13:00")],
            "end": [t("2026-05-12 12:30"), t("2026-05-12 13:25")],
            "state": ["Driving", "Charging"],
        }
    )
    g = insights.activity_grid(seg, "UTC")
    assert g["minutes"].tolist() == [45, 60, 30, 25]
    assert g["span_minutes"].tolist() == [135, 135, 135, 25]
    assert g.loc[0, "span_start"] == t("2026-05-12 10:15") and g.loc[0, "span_end"] == t("2026-05-12 12:30")
