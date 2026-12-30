"""동의한 전환을 A의 트랜잭션 안에서 다시 검사하고, 원호출 종료와 후속 접수를 함께 남기거나 함께 되돌린다 (#302).

견적 재검사(#301)와 종료·접수(A)는 주입한다. 여기의 가짜 A는 실제 테이블에 쓴다.
"""
import os
from datetime import timedelta
from typing import NamedTuple

import pytest
from test_dispatch_store import dsn, race, run, w  # noqa: F401

from dispatch import repository as repo
from dispatch.mode_switch import Switched, prepare_after_commit, switch

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
OLD, NEW = "C-SW", "C-SW-2"


class Preview(NamedTuple):
    reason: str | None
    data: dict | None


def original(w):
    w.add("parties", party_id="PA-SW", party_status="ACTIVE", mode="EXTERNAL_POOL", ready_at=w.at("13:00:00"))
    w.person("P1R", "PA-SW", 0)
    w.add("calls", call_id=OLD, party_id="PA-SW", policy_id="FARE-12", origin="SRID=4326;POINT(127.0731 37.5154)", origin_name="잠실종합운동장",
          mode="EXTERNAL_POOL", requested_at=w.at("13:00:00"), wait_limit_at=w.at("13:30:00"), payment_type="CARD", request_key=OLD)
    w.add("call_conditions", call_id=OLD, ready_at=w.at("13:00:00"), headcount=1, taxi_type="MEDIUM", wait_limit=30)


async def shown(conn):
    """#301 recheck가 잠금 안에서 돌려주는 것."""
    call = (await repo.load_calls(conn, [OLD]))[OLD]
    basis = {name: call[name] for name in ("call_id", "status", "version", "state_version", "route_version", "dispatch_generation", "rep_id")}
    basis |= {"wait_limit_at": call["wait_limit_at"], "target_mode": "SOLO", "headcount": 1}
    now = await repo.clock(conn)
    return Preview(None, {"call_id": OLD, "target_mode": "SOLO", "quote_id": "Q1", "basis": basis, "valid_until": now + timedelta(seconds=30)})


async def end_original(conn, data, now):
    await conn.execute("update calls set status = 'CANCELED', state_version = state_version + 1 where call_id = %s", (OLD,))
    await repo.note_call(conn, OLD, "REQUESTED", "CANCELED", "MODE_CHANGED", "CUSTOMER", now)


async def open_successor(conn, data, now, wait_limit_at=None):
    await conn.execute("insert into parties (party_id, party_status, mode, ready_at) values ('PA-SW2', 'ACTIVE', 'SOLO', %s)", (now,))
    await conn.execute("insert into party_members (participant_id, party_id, member_id, role, invite_seq, invite_status, dropoff,"
                       " dropoff_name, dropoff_address) select 'P1R-2', 'PA-SW2', member_id, role, invite_seq, invite_status, dropoff,"
                       " dropoff_name, dropoff_address from party_members where participant_id = 'P1R'")
    await conn.execute("insert into calls (call_id, party_id, parent_call_id, policy_id, origin, origin_name, mode, requested_at, wait_limit_at,"
                       " payment_type, request_key) select %s, 'PA-SW2', call_id, policy_id, origin, origin_name, 'SOLO', %s,"
                       " coalesce(%s, wait_limit_at), payment_type, %s from calls where call_id = %s", (NEW, now, wait_limit_at, NEW, OLD))
    return NEW


def do(w, recheck=shown, end=end_original, open_=open_successor):
    async def step(conn):
        async with conn.transaction():  # A의 트랜잭션
            return await switch(conn, OLD, recheck=recheck, end_original=end, open_successor=open_)
    return run(w, step)


def state(w):
    return (w.one("select status from calls where call_id = %s", OLD), w.one("select count(*) from calls where parent_call_id = %s", OLD),
            w.one("select dispatch_job_id from calls where call_id = %s", OLD))


def own_job(w):
    w.add("dispatch_jobs", job_id="J-SW", request_body="{}", basis="{}")
    w.sql("update calls set dispatch_job_id = 'J-SW' where call_id = %s", OLD)


def test_consented_switch_ends_the_original_and_opens_one_successor(w):
    original(w)
    own_job(w)
    done = do(w)
    assert (done.reason, done.call_id, done.follow_up["call_id"]) == (None, OLD, NEW)
    assert state(w) == ("CANCELED", 1, None)


def test_sending_again_keeps_one_successor(w):
    original(w)
    do(w)
    again = do(w)
    assert (again.reason, again.follow_up["call_id"]) == ("ALREADY_SWITCHED", NEW)
    assert state(w)[:2] == ("CANCELED", 1)


def test_concurrent_consents_open_one_successor(w):
    original(w)

    async def step(conn):
        async with conn.transaction():
            return await switch(conn, OLD, recheck=shown, end_original=end_original, open_successor=open_successor)

    found = race(w, step, step)
    assert sorted(str(x.reason) for x in found) == ["ALREADY_SWITCHED", "None"]


@pytest.mark.parametrize("reason", ["PRICE_INCREASED", "QUOTE_EXPIRED", "BASIS_CHANGED"])
def test_refused_recheck_changes_nothing(w, reason):
    original(w)
    own_job(w)

    async def refused(conn):
        return Preview(reason, None)

    assert do(w, recheck=refused).reason == reason
    assert state(w) == ("REQUESTED", 0, "J-SW")


@pytest.mark.parametrize("change, reason", [
    ("update calls set version = version + 1", "BASIS_CHANGED"),
    ("update calls set dispatch_generation = dispatch_generation + 1", "BASIS_CHANGED"),
    ("update fake.clock set at = at + interval '31 seconds'", "QUOTE_EXPIRED"),
])
def test_change_after_the_recheck_is_caught_before_writing(w, change, reason):
    original(w)

    async def late(conn):
        found = await shown(conn)
        await conn.execute(change)
        return found

    assert do(w, recheck=late).reason == reason
    assert state(w)[:2] == ("REQUESTED", 0)


async def broken(conn, data, now):
    raise RuntimeError("접수 거절")


async def later_deadline(conn, data, now):
    return await open_successor(conn, data, now, wait_limit_at=data["basis"]["wait_limit_at"] + timedelta(minutes=1))


async def nothing(conn, data, now):
    return NEW


@pytest.mark.parametrize("steps", [{"open_": broken}, {"open_": later_deadline}, {"open_": nothing}, {"end": nothing}])
def test_failed_step_keeps_the_original_call_and_its_job(w, steps):
    original(w)
    own_job(w)
    assert do(w, **steps).reason == "SWITCH_FAILED"
    assert state(w) == ("REQUESTED", 0, "J-SW")
    assert w.count("call_events", "call_id = %s", OLD) == 0


def test_partner_waiting_in_the_same_job_is_released_to_search_again(w):
    original(w)
    own_job(w)
    partner = w.one("select call_id from calls where call_id <> %s order by call_id limit 1", OLD)
    w.sql("update calls set dispatch_job_id = 'J-SW' where call_id = %s", partner)
    do(w)
    assert w.one("select dispatch_job_id from calls where call_id = %s", partner) is None
    assert w.one("select status from calls where call_id = %s", partner) == "REQUESTED"


def test_needs_the_callers_transaction(w):
    original(w)

    async def step(conn):
        return await switch(conn, OLD, recheck=shown, end_original=end_original, open_successor=open_successor)

    with pytest.raises(RuntimeError):
        run(w, step)


def test_dispatch_is_prepared_after_commit_only_for_the_same_generation(w):
    original(w)
    done, asked = do(w), []

    async def dispatch(conn, follow_up):
        asked.append(follow_up["call_id"])

    assert run(w, lambda conn: prepare_after_commit(conn, done, dispatch)) is True
    w.sql("update calls set dispatch_generation = dispatch_generation + 1 where call_id = %s", NEW)
    assert run(w, lambda conn: prepare_after_commit(conn, done, dispatch)) is False
    assert asked == [NEW]


def test_rebooking_that_only_mentions_the_reason_is_not_a_switch(w):
    original(w)

    async def ordinary(conn):  # 상태가 안 바뀐 MODE_CHANGED 기록 뒤의 일반 취소와 재예약
        now = await repo.clock(conn)
        await repo.note_call(conn, OLD, "REQUESTED", "REQUESTED", "MODE_CHANGED", "CUSTOMER", now)
        await conn.execute("update calls set status = 'CANCELED' where call_id = %s", (OLD,))
        await repo.note_call(conn, OLD, "REQUESTED", "CANCELED", "USER", "CUSTOMER", now)
        await open_successor(conn, None, now)

    run(w, ordinary)

    async def refused(conn):
        return Preview("STATE_CHANGED", None)

    assert do(w, recheck=refused) == ("STATE_CHANGED", OLD, None)
    fake = Switched(None, OLD, {"call_id": NEW, "mode": "SOLO", "dispatch_generation": 0})
    assert run(w, lambda conn: prepare_after_commit(conn, fake, never)) is False


async def never(conn, follow_up):
    raise AssertionError("부르면 안 된다")


async def ended_earlier(conn, data, now):
    await end_original(conn, data, now - timedelta(seconds=1))


async def names_another(conn, data, now):
    await open_successor(conn, data, now)
    return "C-OTHER"


@pytest.mark.parametrize("steps", [{"end": ended_earlier}, {"open_": names_another}])
def test_successor_that_does_not_match_the_ending_is_rolled_back(w, steps):
    original(w)
    assert do(w, **steps).reason == "SWITCH_FAILED"
    assert state(w)[:2] == ("REQUESTED", 0)


def test_closed_original_is_not_switched_even_if_the_recheck_allows_it(w):
    original(w)
    w.sql("update calls set status = 'CANCELED' where call_id = %s", OLD)
    assert do(w).reason == "BASIS_CHANGED"
    assert w.count("calls", "parent_call_id = %s", OLD) == 0


def test_dispatch_is_not_prepared_inside_the_callers_transaction(w):
    original(w)

    async def step(conn):
        async with conn.transaction():
            done = await switch(conn, OLD, recheck=shown, end_original=end_original, open_successor=open_successor)
            await prepare_after_commit(conn, done, never)

    with pytest.raises(RuntimeError):
        run(w, step)
    assert state(w)[:2] == ("REQUESTED", 0)
