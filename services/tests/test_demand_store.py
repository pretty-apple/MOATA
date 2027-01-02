"""수요 예측 저장: 문서 검사, 멱등, 발행 순서, 동시 발행, 조기 만료, 롤백. DB 시험은 Postgres가 있어야 돈다 (DATABASE_URL)."""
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
    party_id = f"{forecast_id}:0:{ORIGINS[0]}"  # 모델의 형식: {forecast_id}:{i}:{cell}:{k}
    rows[0].update(exits=30, taxi_people=6, parties=[{"id": f"{party_id}:0", "size": 2, "pool": True}, {"id": f"{party_id}:1", "size": 4, "pool": False}])
    return header, rows


def make_unknown(as_of, forecast_id, reason="CALL_REBOOKED_AFTER_AS_OF"):
    return {**make(as_of, forecast_id)[0], "status": "UNKNOWN", "reason": reason}, []


def ago(conn, seconds=0):
    return conn.execute("select date_trunc('second', clock_timestamp())").fetchone()[0] - timedelta(seconds=seconds)


def counts(conn):
    return conn.execute("select (select count(*) from demand_forecasts), (select count(*) from demand_forecast_rows)").fetchone()


def dump(conn):
    """{예측 ID: 문서 전체}와 모든 행."""
    docs = conn.execute("select forecast_id, to_jsonb(f) from demand_forecasts f").fetchall()
    return dict(docs), conn.execute("select * from demand_forecast_rows order by forecast_id, start_at, origin").fetchall()


def get_times(conn, forecast_id):
    return conn.execute("select issued_at, valid_until from demand_forecasts where forecast_id = %s", (forecast_id,)).fetchone()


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
    "party_id_of_other_forecast": lambda h, r: r[0]["parties"][0].update(id="F0:F1:p"),
    "party_id_of_longer_forecast": lambda h, r: r[0]["parties"][0].update(id="F12:p"),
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
@pytest.mark.parametrize("reason", ["CALL_REBOOKED_AFTER_AS_OF", "CALL_CHANGED_AFTER_AS_OF"])
def test_rebooked_or_changed_unknown_expires_every_live_forecast(conn, reason):
    """매분 발행하고 120초를 쓰므로 살아 있는 OK가 둘일 수 있다. 하나만 끝내면 더 오래된 것이 읽힌다."""
    publish(conn, *make(ago(conn, 15), "F1"))
    publish(conn, *make(ago(conn, 10), "F2"))
    docs, rows = dump(conn)
    assert publish(conn, *make_unknown(ago(conn, 5), "F3", reason)) is True

    issued, until = get_times(conn, "F3")
    assert until - issued == timedelta(seconds=120)  # 미상 문서 자신의 만료는 그대로다
    assert get_times(conn, "F1")[1] == get_times(conn, "F2")[1] == issued
    assert latest(conn, issued) is None
    new_docs, new_rows = dump(conn)
    assert new_rows == rows
    for name, doc in docs.items():  # 만료 말고는 바뀌지 않는다
        assert {**new_docs[name], "valid_until": None} == {**doc, "valid_until": None}


@needs_db
def test_rebooked_retry_does_not_expire_the_next_forecast(conn):
    header, _ = make_unknown(ago(conn, 5), "F2")
    publish(conn, *make(ago(conn, 10), "F1"))
    publish(conn, header, [])
    publish(conn, *make(ago(conn), "F3"))
    before = dump(conn)
    assert publish(conn, header, []) is False
    assert dump(conn) == before
    assert latest(conn, get_times(conn, "F3")[0]) == "F3"


@needs_db
@pytest.mark.parametrize("reason", ["NO_SESSION", "CALL_WRITES_PENDING", "MODEL_NOT_INSTALLED"])
def test_other_unknown_keeps_the_live_forecast(conn, reason):
    publish(conn, *make(ago(conn, 5), "F1"))
    docs, rows = dump(conn)
    assert publish(conn, *make_unknown(ago(conn), "F2", reason)) is True
    new_docs, new_rows = dump(conn)
    assert new_docs["F1"] == docs["F1"] and new_rows == rows
    assert latest(conn, get_times(conn, "F2")[0]) == "F1"


@needs_db
def test_rebooked_unknown_leaves_other_venues_and_ended_forecasts(conn):
    publish(conn, *make(ago(conn, 10), "ENDED"))
    conn.execute("update demand_forecasts set as_of = as_of - interval '10 minutes', issued_at = issued_at - interval '10 minutes',"
                 " valid_until = valid_until - interval '10 minutes'")
    publish(conn, *make(ago(conn, 5), "OTHER", "VENUE-2"))
    docs, rows = dump(conn)
    assert publish(conn, *make_unknown(ago(conn), "F1")) is True
    new_docs, new_rows = dump(conn)
    assert {name: new_docs[name] for name in docs} == docs and new_rows == rows


@needs_db
def test_refused_rebooked_unknown_expires_nothing(conn):
    as_of = ago(conn, 5)
    publish(conn, *make(as_of, "F1"))
    before = dump(conn)
    for at, name, error in [(as_of, "F1", "FORECAST_CONFLICT"), (as_of - timedelta(seconds=1), "F2", "OUT_OF_ORDER")]:
        with pytest.raises(ValueError, match=error):
            publish(conn, *make_unknown(at, name))
    assert dump(conn) == before


@needs_db
def test_failed_early_expiry_leaves_no_unknown(conn):
    """만료를 당기지 못하면 미상 문서도 남지 않는다. 남으면 재시도가 중복으로 끝나 앞 OK가 계속 읽힌다."""
    publish(conn, *make(ago(conn, 5), "F1"))
    before, unknown = dump(conn), make_unknown(ago(conn), "F2")
    conn.execute("alter table demand_forecasts add constraint stop_early check (valid_until - issued_at = interval '120 seconds') not valid")
    try:
        with pytest.raises(psycopg.errors.CheckViolation):
            publish(conn, *unknown)
    finally:
        conn.execute("alter table demand_forecasts drop constraint stop_early")
    assert dump(conn) == before
    assert publish(conn, *unknown) is True
    assert get_times(conn, "F1")[1] == get_times(conn, "F2")[0]


@needs_db
@pytest.mark.parametrize("is_kept", [True, False])
def test_unknown_and_early_expiry_appear_together(conn, url, is_kept):
    publish(conn, *make(ago(conn, 5), "F1"))
    before = dump(conn)
    with psycopg.connect(url, autocommit=True) as writer:
        with writer.transaction(force_rollback=not is_kept):
            assert publish(writer, *make_unknown(ago(conn), "F2")) is True
            assert get_times(writer, "F1")[1] == get_times(writer, "F2")[0]
            assert dump(conn) == before  # 커밋 전에는 어느 쪽도 보이지 않는다
    if is_kept:
        assert get_times(conn, "F1")[1] == get_times(conn, "F2")[0]
    else:
        assert dump(conn) == before


@needs_db
def test_rebooked_unknown_expires_a_forecast_it_waited_for(conn, url):
    """앞 OK가 커밋되기 전에 시작한 미상도 잠금을 얻은 뒤 그 OK를 보고 끝낸다."""
    ok, unknown = make(ago(conn, 5), "F1"), make_unknown(ago(conn), "F2")

    def second():
        with psycopg.connect(url, autocommit=True) as other:
            return publish(other, *unknown)

    with ThreadPoolExecutor(1) as pool, psycopg.connect(url, autocommit=True) as first:
        with first.transaction():
            publish(first, *ok)
            waiting = pool.submit(second)
            until = time.monotonic() + 5
            while not conn.execute("select count(*) from pg_stat_activity where datname = current_database()"
                                   " and wait_event_type = 'Lock' and wait_event = 'advisory'").fetchone()[0]:
                assert time.monotonic() < until and not waiting.done(), "잠금을 기다리지 않음"
                time.sleep(0.005)
        assert waiting.result(10) is True
    assert get_times(conn, "F1")[1] == get_times(conn, "F2")[0]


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
