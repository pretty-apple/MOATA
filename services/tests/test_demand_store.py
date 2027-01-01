"""수요 예측 저장: 문서 검사, 멱등, 발행 순서, 동시 발행, 롤백. DB 시험은 Postgres가 있어야 돈다 (DATABASE_URL)."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from prediction.demand_store import publish, slot_starts

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
ORIGINS = ("다사62254600", "다사62254625", "다사62004600", "다사62004625", "다사62504600", "다사62504625", "다사62254575", "다사62004575")
UNKNOWN = {"status": "UNKNOWN", "reason": "NO_DATA", "exits": None, "taxi_people": None, "parties": None}
# #500 planning/demand.py의 LATEST와 같은 조건
LATEST = """
    select forecast_id from demand_forecasts
     where event_venue_id = %(venue)s and status = 'OK' and as_of <= issued_at and issued_at <= %(now)s
       and date_trunc('second', valid_until) > %(now)s and valid_until <= issued_at + interval '120 seconds'
     order by issued_at desc, forecast_id desc limit 1"""


@pytest.fixture
def conn(url):
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("truncate demand_forecasts cascade")
        conn.execute("insert into event_venues (event_venue_id, name) values ('VENUE-1', '잠실'), ('VENUE-2', '고척') on conflict do nothing")
        yield conn


def make(as_of, forecast_id="F1", venue="VENUE-1"):
    header = {"forecast_id": forecast_id, "event_venue_id": venue, "model_version": "m1", "as_of": as_of, "status": "OK", "reason": None}
    rows = [{"start_at": at, "origin": origin, "status": "OK", "reason": None, "exits": 0, "taxi_people": 0, "parties": []}
            for at in slot_starts(as_of) for origin in ORIGINS]
    rows[0].update(exits=30, taxi_people=6, parties=[{"id": f"{forecast_id}:1", "size": 2, "pool": True}, {"id": f"{forecast_id}:2", "size": 4, "pool": False}])
    return header, rows


def ago(conn, seconds=0):
    return conn.execute("select date_trunc('second', clock_timestamp())").fetchone()[0] - timedelta(seconds=seconds)


def counts(conn):
    return conn.execute("select (select count(*) from demand_forecasts), (select count(*) from demand_forecast_rows)").fetchone()


def latest(conn, now):
    found = conn.execute(LATEST, {"venue": "VENUE-1", "now": now}).fetchone()
    return found and found[0]


@pytest.mark.parametrize("second, first", [(0, 15), (1, 20)])
def test_first_slot_rounds_up_but_keeps_the_boundary(second, first):
    at = datetime(2026, 12, 24, 20, first, tzinfo=UTC)
    assert slot_starts(datetime(2026, 12, 24, 20, 5, second, tzinfo=UTC)) == [at, at + timedelta(minutes=5), at + timedelta(minutes=10)]


@needs_db
def test_store_sets_issue_expiry_and_keeps_zero_apart_from_unknown(conn):
    header, rows = make(ago(conn))
    rows[1].update(UNKNOWN)
    assert publish(conn, header, rows) is True
    issued, until, enabled = conn.execute("select issued_at, valid_until, dispatch_enabled from demand_forecasts").fetchone()
    assert header["as_of"] <= issued and until - issued == timedelta(seconds=120) and enabled is False
    saved = conn.execute("select start_at, origin, status, reason, exits, taxi_people, parties from demand_forecast_rows").fetchall()
    assert len(saved) == 24 and sorted(saved, key=lambda r: r[:2]) == sorted((tuple(r.values()) for r in rows), key=lambda r: r[:2])
    assert latest(conn, until - timedelta(seconds=2)) == "F1" and latest(conn, until) is None


@needs_db
def test_unknown_document_has_no_rows_and_is_not_read(conn):
    publish(conn, *make(ago(conn, 5)))
    assert publish(conn, {**make(ago(conn), "F2")[0], "status": "UNKNOWN", "reason": "NO_SESSION"}, []) is True
    assert counts(conn) == (2, 24)
    issued = conn.execute("select max(issued_at) from demand_forecasts").fetchone()[0]
    assert latest(conn, issued) == "F1"  # 직전 OK는 자기 만료까지만 쓴다


@needs_db
def test_retry_is_ignored_and_other_content_is_refused(conn):
    header, rows = make(ago(conn, 5))
    publish(conn, header, rows)
    before = conn.execute("select * from demand_forecasts").fetchall()
    assert publish(conn, header, rows[::-1]) is False
    changed = [{**rows[0], "exits": 31}, *rows[1:]]
    for other in [(header, changed), ({**header, "model_version": "m2"}, rows), ({**header, "event_venue_id": "VENUE-2"}, rows)]:
        with pytest.raises(ValueError, match="FORECAST_CONFLICT"):
            publish(conn, *other)
    assert publish(conn, *make(ago(conn), "F2")) is True
    assert publish(conn, header, rows) is False  # 새 예측이 나온 뒤의 재시도도 같은 답이다
    assert conn.execute("select * from demand_forecasts where forecast_id = 'F1'").fetchall() == before and counts(conn) == (2, 48)


@needs_db
def test_older_same_second_and_future_forecasts_are_refused(conn):
    as_of = ago(conn, 5)
    publish(conn, *make(as_of))
    for at in (as_of - timedelta(seconds=1), as_of, as_of + timedelta(minutes=5)):
        with pytest.raises(ValueError, match="OUT_OF_ORDER"):
            publish(conn, *make(at, "F2"))
    assert counts(conn) == (1, 24)
    assert publish(conn, *make(as_of, "F2", "VENUE-2")) is True  # 순서는 행사장마다 따로 본다


def change_all(rows, **values):
    for r in rows:
        r.update(values)


BROKEN = {
    "header_key_missing": lambda h, r: h.pop("reason"),
    "header_key_extra": lambda h, r: h.update(dispatch_enabled=True),
    "blank_id": lambda h, r: h.update(forecast_id=" "),
    "naive_as_of": lambda h, r: h.update(as_of=h["as_of"].replace(tzinfo=None)),
    "as_of_below_second": lambda h, r: h.update(as_of=h["as_of"].replace(microsecond=1)),
    "ok_with_reason": lambda h, r: h.update(reason="NO_DATA"),
    "unknown_without_reason": lambda h, r: (h.update(status="UNKNOWN"), r.clear()),
    "unknown_with_rows": lambda h, r: h.update(status="UNKNOWN", reason="NO_DATA"),
    "no_rows": lambda h, r: r.clear(),
    "cell_missing": lambda h, r: r.pop(),
    "cell_twice": lambda h, r: r.append(dict(r[0])),
    "slot_shifted": lambda h, r: [x.update(start_at=x["start_at"] + timedelta(minutes=5)) for x in r],
    "row_key_missing": lambda h, r: r[0].pop("taxi_people"),
    "every_row_unknown": lambda h, r: change_all(r, **UNKNOWN),
    "ok_without_count": lambda h, r: r[0].update(exits=None),
    "ok_without_parties": lambda h, r: r[0].update(parties=None),
    "negative": lambda h, r: r[0].update(taxi_people=-1),
    "boolean_count": lambda h, r: r[0].update(exits=True),
    "unknown_as_zero": lambda h, r: r[0].update(UNKNOWN, exits=0),
    "row_unknown_without_reason": lambda h, r: r[0].update(UNKNOWN, reason=None),
    "party_of_five": lambda h, r: r[0]["parties"][0].update(size=5),
    "party_pool_unknown": lambda h, r: r[0]["parties"][0].update(pool=None),
    "party_id_not_global": lambda h, r: r[0]["parties"][0].update(id="1"),
    "party_twice": lambda h, r: r[1].update(parties=[dict(r[0]["parties"][0])]),
}


@pytest.mark.parametrize("name", BROKEN)
def test_broken_document_is_refused_before_the_database(name):
    header, rows = make(datetime(2026, 12, 24, 11, 5, tzinfo=UTC))
    BROKEN[name](header, rows)
    with pytest.raises(ValueError, match="INVALID_"):
        publish(None, header, rows)


@needs_db
def test_failure_in_the_last_row_leaves_nothing(conn):
    header, rows = make(ago(conn))
    with pytest.raises(psycopg.errors.NumericValueOutOfRange):
        publish(conn, header, [*rows[:-1], {**rows[-1], "exits": 2**31}])
    assert counts(conn) == (0, 0)
    assert publish(conn, header, rows) is True


@needs_db
@pytest.mark.parametrize("second_id, is_kept, expected", [("F1", True, False), ("F2", True, "OUT_OF_ORDER"), ("F1", False, True)])
def test_concurrent_publish_waits_for_the_first(conn, url, second_id, is_kept, expected):
    as_of = ago(conn)

    def second():
        with psycopg.connect(url, autocommit=True) as other:
            try:
                return publish(other, *make(as_of, second_id))
            except ValueError as e:
                return str(e)

    with ThreadPoolExecutor(1) as pool, psycopg.connect(url, autocommit=True) as first:
        with first.transaction(force_rollback=not is_kept):
            assert publish(first, *make(as_of)) is True
            waiting = pool.submit(second)
            until = time.monotonic() + 5
            while not conn.execute("select count(*) from pg_stat_activity where datname = current_database()"
                                   " and wait_event_type = 'Lock' and wait_event = 'advisory'").fetchone()[0]:
                assert time.monotonic() < until and not waiting.done(), "잠금을 기다리지 않음"
                time.sleep(0.005)
        assert waiting.result(10) == expected
    assert counts(conn) == (1, 24)


@needs_db
@pytest.mark.parametrize("change", ["dispatch_enabled = true", "valid_until = issued_at + interval '121 seconds'", "valid_until = issued_at",
                                    "issued_at = as_of - interval '1 second'", "reason = 'NO_DATA'", "status = 'UNKNOWN'"])
def test_database_refuses_a_broken_header(conn, change):
    publish(conn, *make(ago(conn)))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("update demand_forecasts set " + change)


@needs_db
@pytest.mark.parametrize("change", ["exits = null", "taxi_people = -1", "parties = null", "parties = '{}'", "status = 'UNKNOWN', reason = 'NO_DATA'"])
def test_database_refuses_a_broken_row(conn, change):
    publish(conn, *make(ago(conn)))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("update demand_forecast_rows set " + change)


@needs_db
def test_rows_go_with_the_document_and_old_forecasts_stay(conn):
    publish(conn, *make(ago(conn)))
    conn.execute("delete from demand_forecasts")
    assert counts(conn) == (0, 0)
    assert conn.execute("select to_regclass('forecasts') is not null").fetchone() == (True,)
