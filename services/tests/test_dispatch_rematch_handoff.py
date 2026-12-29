"""재탐색 의뢰가 해제와 함께 남고, 커밋 뒤 세대마다 한 번 등록되는지 확인한다 (#294)."""
from contextlib import asynccontextmanager

import psycopg
from psycopg.types.json import Jsonb
from test_dispatch_rematch import database, left_alone, linked, rematch_now  # noqa: F401
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import rematch_handoff, search
from dispatch import repository as repo


def connector(w):  # noqa: F811
    @asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    return connect


def pending(w):  # noqa: F811
    return run(w, rematch_handoff.pending)


def generation(w):  # noqa: F811
    return w.one("select dispatch_generation from calls where call_id = 'C-1042'")


def own(w, job_id, minutes):  # noqa: F811
    """register_job이 작업을 붙인 모양. minutes가 음수면 마감이 지난 작업이다."""
    deadline = w.one("select to_char((clock_timestamp() + make_interval(mins => %s)) at time zone 'utc', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')", minutes)
    w.add("dispatch_jobs", job_id=job_id, request_body=Jsonb({"job_id": job_id, "deadline": deadline, "calls": [{"call_id": "C-1042"}]}))
    w.sql("update calls set dispatch_job_id = %s, dispatch_generation = dispatch_generation + 1 where call_id = 'C-1042'", job_id)


@database
def test_the_request_is_the_released_call_itself(left_alone):
    w = left_alone
    assert pending(w) == []
    rematch_now(w)
    assert pending(w) == [("C-1042", generation(w))]


@database
def test_a_failed_registration_is_handed_over_again_until_a_job_owns_the_call(left_alone):
    w = left_alone
    rematch_now(w)
    asked = []

    async def fail(call_id, at):
        asked.append((call_id, at))
        raise RuntimeError("등록 실패")

    async def register(call_id, at):
        asked.append((call_id, at))
        own(w, "J-rematch", 5)
        return "APPLIED"

    async def hand(register):
        return await rematch_handoff.hand_off(connector(w), register)
    first = generation(w)
    assert run(w, lambda _: hand(fail))[0] == {}
    assert run(w, lambda _: hand(register))[0] == {"C-1042": "APPLIED"}
    assert run(w, lambda _: hand(register))[0] == {}  # 작업이 붙은 뒤에는 다시 넘기지 않는다
    assert asked == [("C-1042", first)] * 2


@database
def test_an_expired_job_hands_over_the_next_generation(left_alone):
    w = left_alone
    rematch_now(w)
    first = generation(w)
    own(w, "J-old", -1)
    assert pending(w) == [("C-1042", first + 1)]


@database
def test_nothing_is_handed_over_after_the_window(left_alone):
    w = left_alone
    rematch_now(w)
    w.sql("update trip_parties set left_at = clock_timestamp() - interval '5 minutes' where call_id = 'C-1043'")
    assert pending(w) == []


@database
def test_a_registration_cannot_slip_between_the_two_reads(left_alone, monkeypatch):
    w = left_alone
    rematch_now(w)
    first, read, got_lock = generation(w), search.waiting_groups, []

    async def read_then_register(conn, job_id=None):
        groups = await read(conn, job_id)
        async with await psycopg.AsyncConnection.connect(w.dsn) as other, other.transaction():
            got_lock.append(await repo.try_lock(other))  # 등록은 이 잠금을 얻어야 작업을 붙인다
            if got_lock[-1]:
                own(w, "J-other", 5)
        return groups
    monkeypatch.setattr(search, "waiting_groups", read_then_register)
    assert pending(w) == [("C-1042", first)]
    assert got_lock == [False] and w.one("select dispatch_job_id from calls where call_id = 'C-1042'") is None
