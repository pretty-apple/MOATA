"""중단된 방식 전환을 저장된 사실로 확인해 배차를 이어 간다 (#303). 전환은 #302의 switch가 실제 테이블에 남긴 것이다.

견적 재검사·종료·접수는 test_dispatch_mode_switch의 가짜 A, 배차 등록은 여기의 가짜 dispatch다. 결제 조회는 test_payment_switched가 본다.
"""
import os
from uuid import uuid4

import pytest
from test_dispatch_mode_switch import NEW, OLD, end_original, open_successor, original, shown
from test_dispatch_store import dsn, race, run, w  # noqa: F401

from core.idempotency import once
from dispatch import repository as repo
from dispatch.mode_recovery_run import pending, recover
from dispatch.mode_switch import switch

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
KEY = uuid4()


class Server:
    """멈춘 뒤에 남는 것은 DB뿐이다. 배차 등록과 결제 조회가 불린 횟수를 센다."""

    def __init__(self, w, payment="MATCHED", during=None):
        self.w, self.payment, self.during, self.registered, self.asked = w, payment, during, [], 0

    async def dispatch(self, conn, follow_up):
        """실제 등록처럼 잠근 뒤에 주인이 있는지 본다."""
        async with conn.transaction():
            await repo.lock(conn)
            if (await repo.row(conn, "select dispatch_job_id from calls where call_id = %s", follow_up["call_id"]))["dispatch_job_id"]:
                return
            await conn.execute("insert into dispatch_jobs (job_id, request_body, basis) values ('J-RC', '{}', '{}')")
            await conn.execute("update calls set dispatch_job_id = 'J-RC', dispatch_generation = dispatch_generation + 1 where call_id = %s", (follow_up["call_id"],))
        self.registered.append(follow_up["call_id"])

    async def check(self, conn, old, new):
        assert (old, new) == (OLD, NEW)
        self.asked += 1
        if self.during:
            self.during()
        return self.payment

    def step(self, call_id=OLD):
        return lambda conn: recover(conn, call_id, self.dispatch, self.check)

    def go(self, call_id=OLD):
        done = run(self.w, self.step(call_id))
        return done.action, done.reason, done.call_id


def accept(w, open_=open_successor, fail=None):
    """공개 API가 할 일: 전환과 재전송 응답을 한 트랜잭션에 남긴다. fail이면 커밋하기 직전에 멈춘다."""
    async def step(conn):
        async def work():
            done = await switch(conn, OLD, recheck=shown, end_original=end_original, open_successor=open_)
            if fail:
                raise fail
            return {"data": {"call_id": done.follow_up["call_id"], "mode": done.follow_up["mode"]}}
        return await once(conn, "M-P1R", KEY, "hash", work)
    answer = run(w, step)
    w.sql("update idempotency_keys set created_at = %s", w.at("13:04:02"))  # 시험의 시계는 now()를 바꾸지 않는다
    return answer


def state(w):
    return (w.one("select status from calls where call_id = %s", OLD), w.sql("select call_id, status, dispatch_job_id from calls where parent_call_id = %s", OLD))


def test_stopped_before_commit_keeps_the_original_and_can_be_sent_again(w):
    original(w)
    with pytest.raises(ConnectionError):
        accept(w, fail=ConnectionError())
    server = Server(w)
    assert server.go() == ("KEEP_ORIGINAL", None, OLD)
    assert state(w) == ("REQUESTED", []) and w.count("idempotency_keys") == 0
    accept(w)
    assert server.go() == ("RESUME_REGISTRATION", None, NEW)


def test_stopped_after_commit_is_registered_once(w):
    original(w)
    answer, server = accept(w), Server(w)
    assert run(w, lambda conn: pending(conn))[0][1] == OLD
    assert server.go() == ("RESUME_REGISTRATION", None, NEW)
    assert [server.go() for _ in range(3)] == [("REPLAY", None, NEW)] * 3
    assert (server.registered, server.asked) == ([NEW], 1)  # 등록한 뒤에는 결제도 다시 묻지 않는다
    assert state(w) == ("CANCELED", [(NEW, "REQUESTED", "J-RC")])
    assert run(w, lambda conn: pending(conn)) == []
    assert accept(w) == answer  # 앱이 같은 키로 다시 보내도 처음 답이다


def test_two_workers_register_once(w):
    original(w)
    accept(w)
    server = Server(w)
    found = race(w, server.step(), server.step())
    assert server.registered == [NEW]
    assert {f.action for f in found} <= {"RESUME_REGISTRATION", "REPLAY"}


def test_registered_by_another_while_asking_about_the_payment(w):
    original(w)
    accept(w)
    server = Server(w, during=lambda: w.sql("update calls set dispatch_generation = 1 where call_id = %s", NEW))
    assert server.go() == ("REPLAY", None, NEW) and server.registered == []


def test_unclear_payment_waits_and_is_resumed_when_it_clears(w):
    original(w)
    accept(w)
    server = Server(w, payment="UNCLEAR")
    assert server.go() == ("HOLD", "PAYMENT_UNCLEAR", NEW) and server.registered == []
    server.payment = "MATCHED"
    assert server.go() == ("RESUME_REGISTRATION", None, NEW)


def test_first_deadline_is_kept(w):
    original(w)
    accept(w)
    server = Server(w)
    w.set("13:30:00")
    assert server.go() == ("LEAVE_TO_EXPIRY", None, NEW)
    assert (server.registered, server.asked, run(w, lambda conn: pending(conn))) == ([], 0, [])


def test_deadline_that_passes_while_asking(w):
    original(w)
    accept(w)
    server = Server(w, during=lambda: w.set("13:30:00"))
    assert server.go() == ("LEAVE_TO_EXPIRY", None, NEW) and server.registered == []


@pytest.mark.parametrize("change", [
    "delete from idempotency_keys",
    "update idempotency_keys set response = null",
    "update idempotency_keys set response = '{\"data\": {\"call_id\": \"C-OTHER\"}}'",
    "update idempotency_keys set user_id = 'M-P2R'",
    "update idempotency_keys set created_at = created_at + interval '1 minute'",  # 접수한 뒤의 다른 요청
])
def test_switch_without_its_record_is_held(w, change):
    original(w)
    accept(w)
    w.sql(change)
    server = Server(w)
    assert server.go() == ("HOLD", "RECORD_MISSING", NEW) and (server.registered, server.asked) == ([], 0)


def test_benefits_left_on_the_original_are_returned_once(w):
    original(w)
    accept(w)
    w.add("benefit_entries", entry_id="B-OLD", member_id="M-P1R", participant_id="P1R", kind="POINT", action="RESERVE", amount=-500, request_key="B-OLD")
    server = Server(w, payment="UNCLEAR")
    server.go(), server.go()
    assert w.sql("select action, amount from benefit_entries where prior_entry_id = 'B-OLD'") == [("RELEASE", 500)]


def test_ordinary_calls_are_left_alone(w):
    original(w)
    server = Server(w)
    assert server.go() == ("KEEP_ORIGINAL", None, OLD)
    assert server.go("C-NONE") == ("HOLD", "CALL_NOT_FOUND", "C-NONE")

    async def rebook(conn):  # 직접 취소한 뒤의 재예약
        now = await repo.clock(conn)
        await conn.execute("update calls set status = 'CANCELED' where call_id = %s", (OLD,))
        await repo.note_call(conn, OLD, "REQUESTED", "CANCELED", "USER", "CUSTOMER", now)
        await open_successor(conn, None, now)
    run(w, rebook)
    assert server.go() == ("HOLD", "NOT_A_SWITCH", OLD)
    assert (server.registered, server.asked, run(w, lambda conn: pending(conn))) == ([], 0, [])


def test_failed_registration_can_be_tried_again(w):
    original(w)
    accept(w)
    server = Server(w)

    async def broken(conn, follow_up):
        raise ConnectionError
    with pytest.raises(ConnectionError):
        run(w, lambda conn: recover(conn, OLD, broken, server.check))
    assert server.go() == ("RESUME_REGISTRATION", None, NEW)


def test_needs_no_open_transaction(w):
    original(w)

    async def step(conn):
        async with conn.transaction():
            await recover(conn, OLD, None)
    with pytest.raises(RuntimeError):
        run(w, step)
