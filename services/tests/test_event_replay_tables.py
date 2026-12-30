import os

import psycopg
import pytest

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")

NOW = "2027-01-05T05:00:00Z"
SESSION = {"event_venue_id": "venue_jamsil", "name": "야구", "kind": "BASEBALL", "starts_at": "2027-01-05T02:15:00Z",
           "expected_end_at": "2027-01-05T05:40:00Z", "attendance": 15527, "inning": 9, "score_gap": 10}


def add(conn, table, key, **values):
    names = ", ".join(values)
    marks = ", ".join(f"%({name})s" for name in values)
    return conn.execute(f"insert into {table} ({names}) values ({marks}) returning {key}", values).fetchone()[0]


def start_replay(conn):
    return add(conn, "event_replays", "replay_id", scenario_id="jamsil-2024-08-03", event_venue_id="venue_jamsil",
               story_started_at="2024-08-03T11:45:00Z", started_at=NOW)


@pytest.fixture
def conn(url):
    with psycopg.connect(url) as conn:
        conn.execute("insert into event_venues (event_venue_id, name) values ('venue_jamsil', '잠실')")
        conn.execute("insert into zones (zone_id, event_venue_id, name, location, status) values"
                     " ('zone_east', 'venue_jamsil', '동문', 'SRID=4326;POINT(127.07684 37.5154)', 'ACTIVE')")
        yield conn
        conn.rollback()


def test_one_running_replay_per_venue(conn):
    first = start_replay(conn)
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        start_replay(conn)
    end = "update event_replays set ended_at = created_at + %s::interval where replay_id = %s"
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(end, ("-1 second", first))
    conn.execute(end, ("0 seconds", first))
    assert start_replay(conn) != first


@pytest.mark.parametrize("wrong", [
    {"kind": "SOCCER"}, {"attendance": -1}, {"inning": 0}, {"score_gap": -1}, {"expected_end_at": SESSION["starts_at"]}])
def test_wrong_session_is_rejected(conn, wrong):
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        add(conn, "event_sessions", "event_session_id", **SESSION | wrong)
    assert add(conn, "event_sessions", "event_session_id", **SESSION, replay_id=start_replay(conn)).startswith("evs_")


def test_forecast_keeps_one_value_per_bucket_and_zone(conn):
    session = add(conn, "event_sessions", "event_session_id", **SESSION)
    bucket = {"event_session_id": session, "computed_at": NOW, "bucket_at": NOW}
    zone = {**bucket, "zone_id": "zone_east", "taxi_people": 9}
    with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
        add(conn, "egress_forecast_zones", "zone_id", **zone)
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        add(conn, "egress_forecasts", "bucket_at", **bucket, leaving_people=5, taxi_people=6)
    add(conn, "egress_forecasts", "bucket_at", **bucket, leaving_people=400, taxi_people=12)
    add(conn, "egress_forecast_zones", "zone_id", **zone)
    for table, row in [("egress_forecasts", {**bucket, "leaving_people": 1, "taxi_people": 1}), ("egress_forecast_zones", zone)]:
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            add(conn, table, "bucket_at", **row)
