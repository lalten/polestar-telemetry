"""Hero's Path: place labelling and stop derivation on small synthetic frames (made-up coordinates)."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from polestar import collect, config, path

HOME, FAR = (57.7000, 11.9000), (57.8000, 12.1000)
CFG = {"locations": [{"name": "Home", "lat": HOME[0], "lon": HOME[1], "radius_m": 100}]}


def loc(rows: list[tuple[str, float, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "time": pd.to_datetime([r[0] for r in rows], utc=True),
            "coordinate.latitude": [r[1] for r in rows],
            "coordinate.longitude": [r[2] for r in rows],
        }
    )


def test_configured_location_names_a_nearby_position_and_others_are_clustered() -> None:
    near_home = (HOME[0] + 0.0003, HOME[1])  # ~33 m
    df = loc(
        [
            ("2026-11-10 08:00", *near_home),
            ("2026-11-10 09:00", *FAR),
            ("2026-11-11 09:00", FAR[0] + 0.0004, FAR[1]),
            ("2026-11-12 09:00", 58.5, 12.5),
        ]
    )
    pos, places, _ = path.label_positions(df, CFG)
    assert list(pos["place"]) == ["Home", "Place 1", "Place 1", "Place 2"]  # the busiest cluster is Place 1
    assert set(places) == {"Home", "Place 1", "Place 2"}
    assert places["Home"] == HOME  # configured coordinates win


def test_position_outside_the_radius_is_not_home() -> None:
    df = loc([("2026-11-10 08:00", HOME[0] + 0.002, HOME[1])])  # ~220 m
    pos, _, _ = path.label_positions(df, CFG)
    assert list(pos["place"]) == ["Place 1"]


def test_no_positions_gives_no_places() -> None:
    pos, places, _ = path.label_positions(pd.DataFrame(), CFG)
    assert pos.empty and places == {}


def trips(rows: list[tuple[Any, ...]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "start": pd.to_datetime([r[0] for r in rows], utc=True),
            "end": pd.to_datetime([r[1] for r in rows], utc=True),
            "km": [r[2] for r in rows],
        }
    )


def test_stops_use_the_position_before_the_start_and_after_the_end() -> None:
    df = loc([("2026-11-10 07:00", *HOME), ("2026-11-10 09:00", *FAR), ("2026-11-10 18:30", *HOME)])
    pos, _, _ = path.label_positions(df, CFG)
    t = path.stops(
        trips([("2026-11-10 08:00", "2026-11-10 08:30", 20.0), ("2026-11-10 18:00", "2026-11-10 18:20", 20.0)]), pos
    )
    assert list(t["frm"]) == ["Home", "Place 1"]
    assert list(t["to"]) == ["Place 1", "Home"]
    assert len(path.drawable(t)) == 2


def test_a_trip_without_a_later_position_is_kept_but_not_drawn() -> None:
    df = loc([("2026-11-10 07:00", *HOME)])
    pos, _, _ = path.label_positions(df, CFG)
    t = path.stops(trips([("2026-11-10 08:00", "2026-11-10 08:30", 20.0)]), pos)
    assert len(t) == 1 and t["to"].isna().all()
    assert path.drawable(t).empty


def test_the_destination_must_come_before_the_next_trip_starts() -> None:
    df = loc([("2026-11-10 07:00", *HOME), ("2026-11-10 12:00", *FAR)])
    pos, _, _ = path.label_positions(df, CFG)
    t = path.stops(
        trips([("2026-11-10 08:00", "2026-11-10 08:30", 5.0), ("2026-11-10 09:00", "2026-11-10 09:20", 5.0)]), pos
    )
    assert t["to"].isna().tolist() == [True, False]  # a late position belongs to the second trip's end
    assert list(t["frm"]) == ["Home", "Home"]


def test_a_round_trip_is_not_drawn_and_unknown_stays_do_not_break_the_timeline() -> None:
    df = loc([("2026-11-10 07:00", *HOME), ("2026-11-10 09:00", *HOME)])
    pos, _, _ = path.label_positions(df, CFG)
    t = path.stops(trips([("2026-11-10 08:00", "2026-11-10 08:30", 3.0)]), pos)
    assert path.drawable(t).empty
    rows = path.stays(t, pd.Timestamp("2026-11-10 06:00", tz="UTC"), pd.Timestamp("2026-11-10 12:00", tz="UTC"))
    assert set(rows["kind"]) == {"Stay", "Driving"}


def test_day_range_keeps_calendar_days_across_the_daylight_saving_change() -> None:
    today = pd.Timestamp("2026-11-17 13:00", tz="Europe/Stockholm").normalize()  # DST ended on 25 Oct
    first = pd.Timestamp("2026-10-01", tz="Europe/Stockholm")
    days = path.day_range(first, today, 30)
    assert days[-1] == today and len(days) == 30
    assert all(d.hour == 0 for d in days)  # no day shifted to 23:00
    assert path.day_range(today, today, 30) == [today]  # not before the first trip


def test_a_saved_label_names_a_grouped_place_and_never_a_configured_one() -> None:
    df = loc([("2026-11-10 09:00", *FAR), ("2026-11-11 09:00", *FAR), ("2026-11-12 09:00", 58.5, 12.5)])
    seed = path.seed_key(*FAR)
    pos, places, seeds = path.label_positions(df, CFG, {seed: "Gym"})
    assert list(pos["place"]) == ["Gym", "Gym", "Place 2"]
    assert seeds == {"Gym": seed, "Place 2": path.seed_key(58.5, 12.5)}
    assert "Gym" in places and "Place 1" not in places


def test_a_label_that_clashes_with_another_name_is_made_unique() -> None:
    df = loc([("2026-11-10 09:00", *HOME), ("2026-11-10 10:00", *FAR), ("2026-11-10 11:00", 58.5, 12.5)])
    saved = {path.seed_key(*FAR): "Home", path.seed_key(58.5, 12.5): "Home"}  # "Home" is a configured name
    _pos, places, seeds = path.label_positions(df, CFG, saved)
    assert sorted(set(places)) == ["Home", "Home (2)", "Home (3)"]
    assert len(set(seeds)) == 2


def test_the_seed_key_survives_new_readings_and_a_changing_rank() -> None:
    first = loc([("2026-11-10 09:00", *FAR), ("2026-11-10 10:00", 58.5, 12.5)])
    seed = path.seed_key(*FAR)
    _, _, before = path.label_positions(first, CFG)
    more = loc(
        [("2026-11-10 09:00", *FAR), ("2026-11-10 10:00", 58.5, 12.5)]
        + [(f"2026-11-1{d} 10:00", 58.5, 12.5) for d in (1, 2, 3)]
        + [("2026-11-15 09:00", FAR[0] + 0.0003, FAR[1])]
    )  # the other place is now the busiest
    _, _, after = path.label_positions(more, CFG)
    assert before["Place 1"] == seed and after["Place 2"] == seed  # the number moved, the key did not


def test_places_do_not_count_time_before_the_first_data() -> None:
    df = loc([("2026-11-10 07:00", *HOME), ("2026-11-10 09:00", *HOME)])
    pos, _, _ = path.label_positions(df, CFG)
    t = path.stops(trips([("2026-11-10 08:00", "2026-11-10 08:30", 3.0)]), pos)
    now = pd.Timestamp("2026-11-10 12:00", tz="UTC")
    table = path.places_table(t, now, 30, first_seen=pos["time"].min())
    assert table["time there (h)"].sum() == 4  # 07:00-08:00 and 08:30-12:00, not 30 days


def test_label_positions_matches_wider_location_when_closer_location_has_smaller_radius() -> None:
    campus = (57.7000, 11.9000)
    garage = (57.7005, 11.9000)  # ~56 m from Campus
    point = (57.7010, 11.9000)  # ~56 m from Garage (>30 m), ~111 m from Campus (<=200 m)
    cfg = {
        "locations": [
            {"name": "Garage", "lat": garage[0], "lon": garage[1], "radius_m": 30},
            {"name": "Campus", "lat": campus[0], "lon": campus[1], "radius_m": 200},
        ]
    }
    df = loc([("2026-11-10 08:00", *point)])
    pos, places, _ = path.label_positions(df, cfg)
    assert (m := config.match(cfg, *point)) and m["name"] == "Campus"
    assert list(pos["place"]) == ["Campus"]
    assert places == {"Campus": campus}


def test_trail_figure_hides_slider_current_value() -> None:
    df = loc([("2026-11-10 07:00", *HOME), ("2026-11-10 09:00", *FAR)])
    pos, places, _ = path.label_positions(df, CFG)
    t = path.stops(trips([("2026-11-10 08:00", "2026-11-10 08:30", 20.0)]), pos)
    days = [pd.Timestamp("2026-11-10", tz="UTC")]
    fig = path.trail_figure(places, t, days)
    assert fig.layout.sliders[0].currentvalue.visible is False


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = collect.connect(str(tmp_path / "t.db"))
    yield d
    d.close()


def test_a_label_can_be_set_replaced_and_cleared(db: sqlite3.Connection) -> None:
    assert path.load_labels(db) == {}
    path.set_label(db, "57.7000,11.9000", "  Gym  ")
    path.set_label(db, "57.8000,12.1000", "Parents")
    path.set_label(db, "57.7000,11.9000", "Climbing\n  gym")  # replaced, whitespace tidied
    assert path.load_labels(db) == {"57.7000,11.9000": "Climbing gym", "57.8000,12.1000": "Parents"}
    path.clear_label(db, "57.7000,11.9000")
    assert path.load_labels(db) == {"57.8000,12.1000": "Parents"}


def test_an_empty_or_too_long_label_is_refused(db: sqlite3.Connection) -> None:
    for bad in ("", "   ", "x" * (path.LABEL_MAX_LEN + 1)):
        with pytest.raises(ValueError):
            path.set_label(db, "57.7000,11.9000", bad)
    assert path.load_labels(db) == {}
