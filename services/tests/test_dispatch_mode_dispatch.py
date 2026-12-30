"""전환으로 생긴 후속 호출이 배차 워커의 대상이 되는지와, 넘기는 함수가 저장하지 않는지."""
import logging
import os

import pytest
from test_dispatch_mode_switch import NEW, OLD, do, original
from test_dispatch_solo_inputs import CALL
from test_dispatch_solo_resume import worker  # noqa: F401
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import solo_resume
from dispatch.mode_dispatch import register_follow_up
from dispatch.mode_switch import prepare_after_commit

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
STORED = ("dispatch_jobs", "proposals", "reservations", "driver_requests", "outbox", "call_events")


def converted(w):
    original(w)
    done = do(w)
    assert done.reason is None
    return done


def test_solo_follow_up_is_left_for_the_worker_to_register(w, caplog):
    done = converted(w)
    before = [w.count(t) for t in STORED]
    assert run(w, lambda conn: prepare_after_commit(conn, done, register_follow_up))
    assert run(w, lambda conn: prepare_after_commit(conn, done, register_follow_up))
    assert [w.count(t) for t in STORED] == before and not caplog.records

    async def worker_sees(conn):
        return await solo_resume.pending(conn, 0, 100), await solo_resume.read(conn, NEW)

    pending, step = run(w, worker_sees)
    assert NEW in [call_id for _, call_id in pending] and OLD not in [call_id for _, call_id in pending]
    assert step.action == "REGISTER"


@pytest.mark.parametrize("mode, is_logged", [("PARTY_ONLY", False), ("EXTERNAL_POOL", True)])
def test_only_a_follow_up_the_worker_cannot_take_is_logged(w, caplog, mode, is_logged):
    with caplog.at_level(logging.WARNING):
        run(w, lambda conn: register_follow_up(conn, {"call_id": NEW, "mode": mode, "dispatch_generation": 0}))
    assert (NEW in caplog.text) == is_logged and all(w.count(t) == 0 for t in STORED)


def follow_up_of_a_switch(w, reason="MODE_CHANGED", first="13:00:00", limit="13:19:00", is_same_rider=True, mine="13:19:00"):
    """worker의 단독 호출을 13:04:00에 전환으로 접수된 후속으로 만든다. 원호출은 first에 접수해 limit까지 19분을 기다린다."""
    w.add("parties", party_id="PA-OLD", party_status="ACTIVE", mode="EXTERNAL_POOL")
    w.person("P1OLD", "PA-OLD", 0)
    if is_same_rider:
        rider = w.one("select member_id from party_members where participant_id = %s", "P1" + CALL)
        w.sql("update party_members set member_id = %s where participant_id = 'P1OLD'", rider)
    w.add("calls", call_id=OLD, party_id="PA-OLD", policy_id="FARE-12", origin="SRID=4326;POINT(127.0731 37.5154)", origin_name="잠실종합운동장",
          mode="EXTERNAL_POOL", status="CANCELED", requested_at=w.at(first), wait_limit_at=w.at(limit), payment_type="CARD", request_key=OLD)
    w.add("call_conditions", call_id=OLD, ready_at=w.at(first), headcount=1, taxi_type="MEDIUM", wait_limit=19)
    w.sql("insert into call_events (call_id, before_status, after_status, reason, actor, occurred_at) values (%s, 'REQUESTED', 'CANCELED', %s, 'CUSTOMER', %s)",
          OLD, reason, w.at("13:04:00"))
    w.sql("update calls set parent_call_id = %s, wait_limit_at = %s where call_id = %s", OLD, w.at(mine), CALL)
    w.sql("update call_conditions set wait_limit = 19 where call_id = %s", CALL)


def test_follow_up_with_the_inherited_deadline_is_held_and_asked(w, worker):  # noqa: F811
    follow_up_of_a_switch(w)
    worker.start()
    worker.cycle()
    assert [w.count(t) for t in ("dispatch_jobs", "proposals", "reservations", "driver_requests")] == [1, 1, 1, 1]


@pytest.mark.parametrize("change", [
    {"reason": "CUSTOMER_CANCELED"}, {"limit": "13:18:00"}, {"first": "13:01:00"}, {"is_same_rider": False}, {"mine": "13:23:00"},
], ids=["일반 취소 뒤 재예약", "마감이 다름", "최초 마감이 한도와 다름", "다른 회원", "전환 시각부터 새로 셈"])
def test_deadline_that_the_history_does_not_explain_is_not_held(w, worker, change):  # noqa: F811
    follow_up_of_a_switch(w, **change)
    done, _ = worker.start()
    assert [r["error"] for r in done.values()] == ["MISSING_LIMIT"]
    assert [w.count(t) for t in ("dispatch_jobs", "proposals", "reservations")] == [1, 0, 0]


def test_ordinary_call_after_a_canceled_one_keeps_its_own_deadline(w, worker):  # noqa: F811
    follow_up_of_a_switch(w, reason="CUSTOMER_CANCELED", mine="13:23:00")
    worker.start()
    assert w.count("reservations") == 1
