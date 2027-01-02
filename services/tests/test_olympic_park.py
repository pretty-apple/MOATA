import csv
import json
import runpy
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from prediction import crowd_egress, demand_inputs, demand_worker, schedule_estimates, taxi_demand

END = datetime(2027, 1, 9, 12, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)
VENUE = "venue_olympic_park"
DOME, ARENA, HALL = "FC001247-01", "FC001247-02", "FC001247-03"
MUSE, ART = "FC001247-04", "FC001247-05"
GRIDS = crowd_egress.PARK["grids"]
TRAIN = Path(__file__).parents[2] / "ml/train_olympic_park.py"
PROFILES = {
    "district_share": 1,
    "people_per_ride": 1,
    "app_share": 1,
    "party_weights": [1, 1, 1, 1],
    "pool_rate": 0,
}


def ctx(offset, **profiles):
    starts = [END + (offset + i) * MIN for i in (0, 5, 10)]
    return {
        "as_of": starts[0] - 10 * MIN,
        "starts": starts,
        "origins": GRIDS,
        "profiles": {**PROFILES, **profiles},
    }


def event(hall=DOME, attendance=9000, kind="CONCERT", id="a"):
    return {
        "id": id,
        "kind": kind,
        "attendance": attendance,
        "kopis_hall_id": hall,
        "end_samples": [END],
    }


def session(hall, kind="CONCERT", minutes=None, capacity=5000, id="a"):
    starts_at = END - 180 * MIN
    return {
        "id": id,
        "kind": kind,
        "starts_at": starts_at,
        "expected_end_at": starts_at + minutes * MIN if minutes else None,
        "attendance": None,
        "inning": None,
        "score_gap": None,
        "capacity": capacity,
        "kopis_hall_id": hall,
    }


@pytest.fixture
def run(monkeypatch):
    def run(*sessions):
        monkeypatch.setattr(demand_inputs, "read_sessions", lambda conn, venue: list(sessions))
        monkeypatch.setattr(demand_inputs, "read_calls", lambda conn, ctx: [])
        monkeypatch.setattr(demand_worker, "read_clock", lambda conn: END - 10 * MIN)
        monkeypatch.setattr(demand_worker.demand_store, "publish", lambda *given: True)
        header, rows, _ = demand_worker.run_once(None, VENUE, PROFILES)
        return header, rows

    return run


def test_worker_uses_the_cells_of_both_park_models():
    assert sorted(demand_worker.VENUE_ORIGINS[VENUE]) == sorted(GRIDS)
    assert sorted(taxi_demand.PARK["grids"]) == sorted(GRIDS)
    assert set(crowd_egress.PARK["halls"].values()) == set(GRIDS)


def test_each_audience_leaves_once_from_its_own_hall():
    events = [event(DOME, 9001, id="a"), event(HALL, 2000, id="b"), event(MUSE, 61, id="c")]
    left = dict.fromkeys(GRIDS, 0)
    for offset in range(-75, 150, 15):
        for (_, grid), people in crowd_egress.predict(ctx(offset), events).items():
            left[grid] += people
    halls = crowd_egress.PARK["halls"]
    assert left == {halls[DOME]: 9001, halls[HALL]: 2061, halls[ARENA]: 0}


def test_taxi_grows_with_the_audience():
    def rides(attendance):
        found = event(attendance=attendance)
        return sum(
            taxi_demand.event_rides(found, END + i * 5 * MIN, taxi_demand.PARK)
            for i in range(-12, 24)
        )

    assert rides(10000) == pytest.approx(sum(taxi_demand.PARK["taxi"]["show_per_10k"]))
    assert rides(5000) == pytest.approx(rides(10000) / 2)


def test_taxi_riders_start_where_people_leave():
    context, events = ctx(0), [event(ARENA, 3000)]
    exits = crowd_egress.predict(context, events)
    quiet = taxi_demand.predict(context, [], dict.fromkeys(exits, 0))
    busy = taxi_demand.predict(context, events, exits)
    extra = {key for key in busy if busy[key] > quiet[key]}
    assert extra and {grid for _, grid in extra} == {crowd_egress.PARK["halls"][ARENA]}


@pytest.mark.parametrize(
    "found, reason",
    [(event("FC001247-07"), "GRID_UNOBSERVED"), (event(kind="BASEBALL"), "EVENT_KIND_UNSUPPORTED")],
)
def test_event_without_park_evidence_stays_unknown(found, reason):
    with pytest.raises(ValueError, match=f"^{reason}$"):
        crowd_egress.predict(ctx(0), [found])


@pytest.mark.parametrize(
    "hall, kind, minutes, expected",
    [
        (DOME, "CONCERT", 120, 165),
        (DOME, "FAN_MEETING", 149, 194),
        (DOME, "CONCERT", 150, 150),
        (DOME, "CONCERT", None, 180),
        (ART, "OTHER", 120, 120),
        ("FC002049-01", "CONCERT", 120, 120),
        (None, "CONCERT", 120, 120),
    ],
)
def test_short_announced_park_concerts_end_later(hall, kind, minutes, expected):
    (filled,) = schedule_estimates.fill([session(hall, kind, minutes)])
    assert filled["expected_end_at"] - filled["starts_at"] == expected * MIN
    assert ("expected_end_at" in filled["estimated"]) == (expected != minutes)


def test_concert_and_musical_on_one_night_are_published(run):
    shows = [session(DOME, minutes=120, capacity=15000), session(ART, "OTHER", 170, 1184, "b")]
    header, rows = run(*shows)
    assert (header["status"], header["reason"], len(rows)) == ("OK", None, 9)
    assert header["model_version"].endswith("+EST")
    assert {r["origin"] for r in rows if r["exits"]} == {"다사67004650", "다사67004600"}


def test_unsupported_show_in_an_unknown_hall_hides_the_night(run):
    header, rows = run(session("FC001247-06", "OTHER", 170))
    assert (header["status"], header["reason"], rows) == ("UNKNOWN", "EVENT_KIND_UNSUPPORTED", [])


def test_training_recovers_audience_and_taxi_effects(tmp_path, monkeypatch):
    pytest.importorskip("scipy")

    def save(name, rows):
        with open(tmp_path / name, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        return str(tmp_path / name)

    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(181)]
    nights = {d for i, d in enumerate(days) if i % 7 in (2, 5) and (d.month % 2 or i % 7 == 2)}
    hours, shows = [], []
    for d in days:
        tickets = 2000 if d in nights else None
        for h in range(24):
            extra = {20: 500, 21: 1000, 22: 500}.get(h, 0) if tickets else 0
            at = datetime(d.year, d.month, d.day, h)
            hours.append({"at": at.isoformat(), "people": 300 + extra, "car_people": 100 + extra / 4})
        if tickets:
            starts_at = datetime(d.year, d.month, d.day, 18).isoformat()
            shows.append({"starts_at": starts_at, "runtime_min": 180, "hall_id": DOME, "hall": "돔",
                          "is_popular": 1, "seats": 4000, "tickets": tickets})
    audience = {m: 2000 * sum(d.month == m for d in nights) for m in range(1, 7)}
    length = {m: sum(d.month == m for d in days) for m in range(1, 7)}
    taxi = [
        {"month": f"2025-{m:02d}", "cell": "다사134092", "rides": 100 * length[m] + 0.03 * audience[m]}
        for m in length
    ]
    taxi += [{"month": "2025-01", "cell": c, "rides": 0} for c in ("다사134093", "다사133093")]
    shape = [{"weekday": d, "hour": h, "weight": 1 / 24} for d in range(7) for h in range(24)]
    given = {
        "--hours": save("hours.csv", hours),
        "--shows": save("shows.csv", shows),
        "--holidays": save("holidays.csv", [{"date": "2024-12-25"}]),
        "--taxi-500m": save("taxi.csv", taxi),
        "--taxi-shape": save("shape.csv", shape),
        "--cut": "2025-07-01",
        "--out": str(tmp_path),
    }
    monkeypatch.setattr(sys, "argv", ["train", *(v for pair in given.items() for v in pair)])
    runpy.run_path(str(TRAIN), run_name="__main__")
    people = json.loads((tmp_path / "crowd_egress_olympic_park.json").read_text(encoding="utf-8"))
    rides = json.loads((tmp_path / "taxi_demand_olympic_park.json").read_text(encoding="utf-8"))
    assert sum(people["flow"]["show"]) == pytest.approx(10000, rel=0.1)
    assert sum(rides["taxi"]["show_per_10k"]) == pytest.approx(300, rel=0.01)
    assert rides["taxi"]["background"]["0"]["12"] == pytest.approx(100 / 24, rel=0.01)
