import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from prediction import demand_inputs, demand_worker, event_end, live_inputs, schedule_estimates

AS_OF = datetime(2027, 1, 7, 12, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
PROFILES = {
    "district_share": 0.5,
    "people_per_ride": 2,
    "app_share": 1,
    "party_weights": [1, 1, 1, 1],
    "pool_rate": 0,
}
STUDENT = {"capacity": 5400, "kopis_hall_id": "FC002049-01"}
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def session(id="show", kind="CONCERT", starts_at=AS_OF - 3 * HOUR, **changed):
    empty = dict.fromkeys(
        ("expected_end_at", "attendance", "inning", "score_gap", "capacity", "kopis_hall_id")
    )
    return {"id": id, "kind": kind, "starts_at": starts_at, **empty, **changed}


@pytest.fixture
def run(monkeypatch):
    def run(*sessions):
        monkeypatch.setattr(demand_inputs, "read_sessions", lambda conn, venue: list(sessions))
        monkeypatch.setattr(demand_inputs, "read_calls", lambda conn, ctx: [])
        monkeypatch.setattr(demand_worker, "read_clock", lambda conn: AS_OF)
        monkeypatch.setattr(demand_worker.demand_store, "publish", lambda *given: True)
        header, rows, _ = demand_worker.run_once(None, "venue_test", PROFILES)
        return header, rows

    return run


def total(rows, name):
    return sum(r[name] for r in rows)


def test_empty_end_and_audience_are_estimated_and_marked(run):
    header, rows = run(session(**STUDENT))
    assert (header["status"], header["reason"], len(rows)) == ("OK", None, 24)
    assert header["model_version"].endswith("+EST")
    assert total(rows, "exits") > 0
    assert schedule_estimates.fill([session(**STUDENT)]) == [
        session(**STUDENT, expected_end_at=AS_OF, attendance=2608)
        | {"estimated": ["expected_end_at", "attendance"]}
    ]


def test_known_values_are_kept_and_not_marked(run):
    known = session(**STUDENT, expected_end_at=AS_OF, attendance=0)
    header, rows = run(known)
    assert schedule_estimates.fill([known]) == [known | {"estimated": []}]
    assert not header["model_version"].endswith("+EST")
    assert total(rows, "exits") == 0


@pytest.mark.parametrize(
    "changed", [{}, {"capacity": 5400}, {"capacity": 5400, "kopis_hall_id": "FC999999-01"}]
)
def test_audience_without_evidence_stays_unknown(run, changed):
    header, rows = run(session(**changed))
    assert (header["status"], rows) == ("UNKNOWN", [])


def test_fan_meeting_is_calculated_as_a_concert(run):
    concert, fans = run(session(**STUDENT)), run(session(kind="FAN_MEETING", **STUDENT))
    assert fans == concert
    assert fans[0]["status"] == "OK"


@pytest.mark.parametrize(
    "starts_at, end, is_known",
    [
        (AS_OF - 7 * HOUR, None, True),
        (AS_OF - 5 * HOUR, None, False),
        (AS_OF, None, False),
        (AS_OF + HOUR, None, True),
        (AS_OF - 4 * HOUR, AS_OF - 2 * HOUR, True),
        (AS_OF - 2 * HOUR, AS_OF, False),
        (AS_OF, AS_OF + 2 * HOUR, True),
    ],
)
def test_unsupported_event_only_blocks_the_slots_it_can_change(run, starts_at, end, is_known):
    game = session("game", "OTHER", starts_at, expected_end_at=end)
    header, rows = run(game)
    if is_known:
        assert (header["status"], total(rows, "exits")) == ("OK", 0)
        assert total(rows, "taxi_people") > 0
    else:
        assert (header["status"], header["reason"]) == ("UNKNOWN", "EVENT_KIND_UNSUPPORTED")


def test_far_guess_does_not_mark_this_forecast(run):
    far = session("far", starts_at=AS_OF + 20 * HOUR, **STUDENT)
    header, _ = run(session(**STUDENT, expected_end_at=AS_OF, attendance=3000), far)
    assert header["status"] == "OK"
    assert not header["model_version"].endswith("+EST")


def test_observation_replaces_the_guess():
    guess = schedule_estimates.fill([session(**STUDENT)])[0]
    live = live_inputs.Live()
    times = {"observed_at": AS_OF, "received_at": AS_OF}
    payload = {"attendance": 3100, "delay_min": 15}
    record = {"kind": "SHOW", "source": "OPERATOR", "source_event_id": "1", "payload": payload}
    live_inputs._apply(live, guess, [record | times], AS_OF)
    assert live.sessions[0]["attendance"] == 3100
    assert event_end.predict(live.sessions[0], AS_OF)["end_samples"] == [
        AS_OF + timedelta(minutes=15)
    ]


@needs_db
def test_read_sessions_keeps_empty_ends_and_skips_canceled(url):
    with psycopg.connect(url, autocommit=True) as conn:
        venue = conn.execute(
            "insert into event_venues (name) values ('어림 시험') returning event_venue_id"
        ).fetchone()[0]
        now = conn.execute("select now()").fetchone()[0]
        for name, starts_at, ends_at, status in (
            ("open", now - HOUR, None, "SCHEDULED"),
            ("known", now - 2 * HOUR, now, "SCHEDULED"),
            ("canceled", now - HOUR, None, "CANCELED"),
            ("old", now - 25 * HOUR, None, "SCHEDULED"),
            ("future", now + 25 * HOUR, None, "SCHEDULED"),
        ):
            conn.execute(
                "insert into event_sessions (event_session_id, event_venue_id, name, kind,"
                " starts_at, expected_end_at, source, source_key, status, capacity,"
                " kopis_hall_id) values (%s, %s, %s, 'CONCERT', %s, %s, 'KOPIS', %s, %s,"
                " 5400, 'FC002049-01')",
                (f"{venue}-{name}", venue, name, starts_at, ends_at, f"{venue}-{name}", status),
            )
        found = demand_inputs.read_sessions(conn, venue)
        conn.execute("delete from event_sessions where event_venue_id = %s", (venue,))
    assert {s["id"].rsplit("-")[-1] for s in found} == {"open", "known"}
    assert {(s["capacity"], s["kopis_hall_id"]) for s in found} == {(5400, "FC002049-01")}
