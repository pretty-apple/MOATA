"""모듈 전용 임시 DB에서 두 소비자와 발행·알림 장애를 재현한다. Redis와 소켓은 대역이다."""
import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psycopg
import pytest
from conftest import SECRET, Api
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from test_boarding import add, make_call, person
from test_notice_events import FakeRedis, propose

from core.outbox import publish_pending
from notifications import events, sender
from support import reply_delivery as delivery

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture
def box(url, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", SECRET)
    with psycopg.connect(url, autocommit=True) as conn:
        db = Api(None, conn)
        db.op = add(db, "operators", auth_subject=uuid.uuid4().hex, password_hash="x", display_name="담당", role="CUSTOMER_SUPPORT")
        db.member = person(db, "customer").id
        db.case = inquiry(db, member_id=db.member)
        yield db
        # 워커가 전체 큐를 읽으므로 모듈 전용 DB의 합성 큐를 시험마다 비운다.
        for table in ("notices", "outbox", "replies"):
            conn.execute(f"delete from {table}")


def inquiry(db, **owner):
    return add(db, "cases", kind="INQUIRY", category="FARE", original="문의", **owner)


def queued(db, rid, case=None):
    return add(db, "replies", reply_id=rid, case_id=case or db.case, operator_id=db.op, body="비공개 본문", status="QUEUED")


def state(db):
    return db.sql("select reply_id, status, sent_at is not null from replies order by reply_id")


def pool(url):
    return AsyncConnectionPool(url, min_size=1, max_size=2, open=False)


def test_two_consumers_skip_locked_and_rollback_before_commit(box, url):
    queued(box, "a")
    queued(box, "b")

    async def run():
        async with pool(url) as db, db.connection() as one, db.connection() as two:
            async with one.transaction(force_rollback=True):
                assert await delivery.deliver_one(one, delivery.Sweep())
                assert state(box) == [("a", "QUEUED", False), ("b", "QUEUED", False)]
                assert box.sql("select 1 from outbox") == []
                assert await delivery.deliver_one(two, delivery.Sweep())
                assert not await delivery.deliver_one(two, delivery.Sweep())
            assert state(box) == [("a", "QUEUED", False), ("b", "SENT", True)]
            assert box.sql("select dedupe_key from outbox") == [("b",)]
            assert await delivery.deliver_one(two, delivery.Sweep())
            # 커밋 직후 중단되어도 새 소비자가 다시 공개하지 않는다.
            assert not await delivery.deliver_one(one, delivery.Sweep())

    asyncio.run(run())
    assert state(box) == [("a", "SENT", True), ("b", "SENT", True)]
    assert box.sql("select dedupe_key, entity_kind, entity_key, event_type, payload from outbox order by dedupe_key") == [
        (rid, "CASE", box.case, "case.replied", {}) for rid in ("a", "b")]


def test_commit_reply_lost_and_redis_retry_preserve_the_event(box, url):
    queued(box, "ambiguous")

    async def run():
        sweep = delivery.Sweep()
        async with pool(url) as db, db.connection() as first, db.connection() as second:
            @asynccontextmanager
            async def lost():
                async with first.transaction():
                    yield
                raise OSError("커밋 응답 유실")

            with pytest.raises(OSError):
                await delivery.deliver_one(SimpleNamespace(transaction=lost, execute=first.execute), sweep)
            assert sweep.uncertain == "ambiguous"
            assert not await delivery.deliver_one(second, sweep)
            assert sweep.uncertain is None
            assert not await delivery.deliver_one(second, sweep)
            redis = FakeRedis()

            async def fail(channel, text):
                await redis.publish(channel, text)
                raise ConnectionError

            with pytest.raises(ConnectionError):
                await publish_pending(second, SimpleNamespace(publish=fail))
            assert state(box) == [("ambiguous", "SENT", True)]
            assert box.sql("select 1 from notices") == []
            assert await publish_pending(second, redis) == 1
            assert len(redis.sent) == 2 and redis.sent[0] == redis.sent[1]
            assert box.sql("select count(*) from notices") == [(1,)]

    asyncio.run(run())


def test_collision_and_registration_failure_do_not_starve_later_rows(box, url, monkeypatch, caplog):
    for rid in "abcdefg":
        queued(box, rid)
    for rid, change in [
        ("a", {"event_type": "other"}), ("b", {"entity_kind": "CALL"}), ("c", {"entity_key": "another"}),
        ("d", {"payload": Jsonb({"body": "비공개 본문"})}), ("e", {}), ("f", {"state_version": 1}),
    ]:
        add(box, "outbox", **{"dedupe_key": rid, "event_type": "case.replied", "entity_kind": "CASE",
                              "entity_key": box.case, "payload": Jsonb({}), **change})
    monkeypatch.setattr(delivery, "BATCH", 2)
    original = delivery.add_event

    async def broken(*args, **kwargs):
        await original(*args, **kwargs)
        raise OSError("비공개 본문")

    async def run():
        sweep = delivery.Sweep()
        async with pool(url) as db:
            for _ in range(3):
                await delivery.consume(db, sweep)
            assert sweep.after == "f" and state(box)[4] == ("e", "SENT", True)
            with monkeypatch.context() as patch:
                patch.setattr(delivery, "add_event", broken)
                await delivery.consume(db, sweep)
            assert sweep.after == "" and box.sql("select 1 from outbox where dedupe_key = 'g'") == []
            assert state(box)[-1] == ("g", "QUEUED", False)
            delays = [await delivery.consume(db, sweep) for _ in range(12)]
            assert max(delays) == delivery.MAX_DELAY and min(delays) > 0
            assert state(box) == [(rid, "SENT" if rid in "eg" else "QUEUED", rid in "eg") for rid in "abcdefg"]
            assert box.sql("select count(*) from outbox") == [(7,)]
            box.sql("delete from outbox where dedupe_key not in ('e', 'g')")
            for _ in range(6):
                await delivery.consume(db, sweep)
            assert all(sent for _, _, sent in state(box))
            assert sweep.backlog == 0 and sweep.delay == 0

    asyncio.run(run())
    assert caplog.text.count("처리 적체") >= 2 and "비공개 본문" not in caplog.text


@pytest.mark.parametrize("enabled", [True, False])
def test_only_reporting_member_sees_case_event_and_notice(box, url, monkeypatch, enabled):
    import realtime
    from support import cases, customer_cases
    call = make_call(box)
    owner, party = call.people
    driver = person(box, "driver")
    case = inquiry(box, member_id=owner.id)
    other = inquiry(box, driver_id=driver.id)
    add(box, "case_links", case_id=case, call_id=call.id, relation="CALL")
    add(box, "case_links", case_id=case, driver_id=driver.id, relation="SUBJECT")
    queued(box, "member", case)
    queued(box, "driver", other)
    if not enabled:
        box.sql("update members set notification_settings = %s where member_id = %s", Jsonb({"is_case_result_enabled": False}), owner.id)
    received = []

    class Socket:
        def __init__(self, app, uid):
            self.state = SimpleNamespace(user=(app, uid))

        async def send_text(self, text):
            received.append((self.state.user, json.loads(text)))

    streams = {Socket("customer", uid): uid for uid in (owner.id, party.id, box.member)}
    streams[Socket("driver", driver.id)] = driver.id
    monkeypatch.setattr(realtime, "streams", streams)

    async def run():
        redis = FakeRedis()
        async with pool(url) as db:
            for module in (cases, customer_cases, realtime):
                monkeypatch.setattr(module, "db", db)
            assert not (await customer_cases.get_case(owner.id, case))["replies"]
            assert not (await cases.read_case(driver.id, other))["replies"]
            await delivery.consume(db, delivery.Sweep())
            for detail in (await customer_cases.get_case(owner.id, case), await cases.read_case(driver.id, other)):
                assert "reply_statuses" not in detail and [x["body"] for x in detail["replies"]] == ["비공개 본문"]
            async with db.connection() as conn:
                assert await publish_pending(conn, redis) == 1
                assert await publish_pending(conn, redis) == 0
            event = json.loads(redis.sent[0])
            assert (event["type"], event["scope"], event["scope_id"], event["data"]) == ("case.replied", "CASE", case, {})
            assert all(value not in redis.sent[0] for value in (owner.id, box.op, "비공개 본문"))
            await realtime.deliver(redis.sent[0])
            for wrong in ({"scope": "CALL", "scope_id": call.id}, {"type": "case.future"}, {"scope_id": other},
                          {"scope_id": box.case}, {"event_id": "wrong"}, {"data": {"body": "비공개 본문"}}):
                await realtime.deliver(json.dumps({**event, **wrong}))
            assert received == [(("customer", owner.id), event)]

    asyncio.run(run())
    assert box.sql("select member_id, driver_id, category, title, target_type, target_id, channel, result, recipient_dedupe_key from notices") == [
        (owner.id, None, "CASE", events.CASE_TITLE, "CASE", case, "PUSH" if enabled else "APP", "PENDING" if enabled else "SENT", f"member:{owner.id}")]


def test_repair_only_published_valid_missing_notices(box, url, monkeypatch):
    async def run():
        redis = FakeRedis()
        async with pool(url) as db, db.connection() as conn:
            queued(box, "missing")
            assert await delivery.deliver_one(conn, delivery.Sweep())
            with monkeypatch.context() as patch:
                patch.setattr(events, "CASE_NOTICES", events.CASE_NOTICES.replace("insert into notices", "insert into absent_table"))
                assert await publish_pending(conn, redis) == 1
            assert box.sql("select published_at is not null from outbox") == [(True,)]
            assert box.sql("select 1 from notices") == []
            queued(box, "failed_push")
            assert await delivery.deliver_one(conn, delivery.Sweep())
            assert await publish_pending(conn, redis) == 1
            box.sql("update notices set result = 'FAILED'")
            queued(box, "unpublished")
            assert await delivery.deliver_one(conn, delivery.Sweep())
            driver = inquiry(box, driver_id=person(box, "driver").id)
            for rid, change in [
                ("orphan", {}), ("queued", {}), ("failed", {}), ("driver", {"entity_key": driver}), ("wrong", {"entity_key": "wrong"}),
                ("type", {"event_type": "case.other"}), ("scope", {"entity_kind": "CALL"}), ("data", {"payload": Jsonb({"x": 1})}),
            ]:
                if rid != "orphan":
                    queued(box, rid, driver if rid == "driver" else box.case)
                    if rid != "queued":
                        box.sql("update replies set status = %s, sent_at = now() where reply_id = %s", "FAILED" if rid == "failed" else "SENT", rid)
                add(box, "outbox", **{"dedupe_key": rid, "event_type": "case.replied", "entity_kind": "CASE", "entity_key": box.case,
                                     "payload": Jsonb({}), "published_at": "2026-12-29T00:00:00Z", **change})
            for _ in range(2):
                after = 0
                for _ in range(7):
                    after = await events.repair_case_notices(conn, after, 2)
                    if not after:
                        break
                assert after == 0
            assert len(redis.sent) == 2

    asyncio.run(run())
    assert box.sql("select recipient_dedupe_key, channel, result from notices order by recipient_dedupe_key") == [
        (f"failed_push:{box.member}", "PUSH", "FAILED"), (f"missing:{box.member}", "APP", "SENT")]


def test_case_notice_error_keeps_call_notice_in_same_batch(box, url, monkeypatch):
    call = make_call(box, 1)
    add(box, "outbox", entity_kind="CALL", event_type="dispatch.assigned", entity_key=call.id, payload=Jsonb({}))
    queued(box, "missing")
    monkeypatch.setattr(events, "CASE_NOTICES", events.CASE_NOTICES.replace("insert into notices", "insert into absent_table"))

    async def run():
        async with pool(url) as db, db.connection() as conn:
            assert await delivery.deliver_one(conn, delivery.Sweep())
            assert await publish_pending(conn, FakeRedis()) == 2

    asyncio.run(run())
    assert box.sql("select member_id, target_type, target_id from notices") == [(call.people[0].id, "CALL", call.id)]
    assert box.sql("select 1 from outbox where published_at is null") == []


@pytest.mark.parametrize("blocked", ["member", "replies_table"])
def test_case_lock_does_not_expire_dispatch_push(box, url, blocked):
    queued(box, "locked")
    queued(box, "free", inquiry(box, member_id=person(box, "customer").id))
    call = make_call(box, 1)
    rider = call.people[0].id
    [(session,)] = box.sql("select session_id from sessions where member_id = %s", rider)
    token = uuid.uuid4().hex
    add(box, "push_tokens", session_id=session, device_id=uuid.uuid4().hex, platform="ANDROID", push_token=token)
    proposal = propose(box)
    redis, push = FakeRedis(), AsyncMock()
    push.send.return_value = "SENT"

    async def run():
        async with pool(url) as db:
            await delivery.consume(db, delivery.Sweep())
            with psycopg.connect(url) as locker:
                if blocked == "member":
                    locker.execute("select 1 from members where member_id = %s for update", (box.member,))
                else:
                    # 회원 이외의 경합도 공용 경로에서는 한 번만 기다린다.
                    locker.execute("lock table replies in access exclusive mode")
                async with db.connection() as conn:
                    execute = AsyncMock(wraps=conn.execute)
                    publisher = SimpleNamespace(transaction=conn.transaction, execute=execute)
                    # 기존 1초 대기만으로도 발신에 필요한 1초가 남지 않는다.
                    [(deadline,)] = box.sql(
                        "update proposals set expires_at = clock_timestamp() + interval '2 seconds'"
                        " where proposal_id = %s returning expires_at", proposal)
                    add(box, "outbox", entity_kind="CALL", event_type="proposal.created", entity_key=call.id,
                        payload=Jsonb({"proposal_id": proposal, "expires_at": deadline.isoformat()}))
                    async with conn.transaction():
                        await conn.execute("set local statement_timeout = '5s'")
                        assert await publish_pending(publisher, redis) == 3
                        settings = await conn.execute("select current_setting('lock_timeout'), current_setting('statement_timeout')")
                        assert await settings.fetchone() == ("1s", "5s")
                    assert sum(c.args[0] == events.CASE_NOTICES for c in execute.await_args_list) == 1
                assert await sender.send_pending(db, push) == (2 if blocked == "member" else 1)
                push.send.assert_awaited_once()
                message = push.send.await_args.args[0]
                assert message["token"] == token and message["data"]["target_id"] == call.id
                assert int(message["android"]["ttl"].removesuffix("s")) >= 1
                assert box.sql("select result, sent_at < %s from notices where member_id = %s", deadline, rider) == [("SENT", True)]
                assert box.sql("select 1 from notices where member_id = %s", box.member) == []
            async with db.connection() as conn:
                assert await events.repair_case_notices(conn, 0, 10) == 0
                assert await publish_pending(conn, redis) == 0
            assert await sender.send_pending(db, push) == 0
            push.send.assert_awaited_once()

    asyncio.run(run())
    assert len(redis.sent) == 3
    assert box.sql("select channel, result from notices where member_id = %s", box.member) == [("APP", "SENT")]
    assert box.sql("select channel, result from notices where category = 'CASE' and member_id <> %s", box.member) == [
        ("PUSH", "NO_DEVICE") if blocked == "member" else ("APP", "SENT")]


@pytest.mark.parametrize("blocked", ["member", "recipient_key"])
def test_repair_continues_within_and_across_windows_then_wraps_once(box, url, blocked):
    members = [box.member, person(box, "customer").id, person(box, "customer").id]
    for rid, member in zip("abc", members):
        queued(box, rid, inquiry(box, member_id=member))
    redis = FakeRedis()
    saved = "select recipient_dedupe_key, channel, result from notices order by recipient_dedupe_key"
    expected = [(f"{rid}:{member}", "APP", "SENT") for rid, member in zip("abc", members)]

    async def run():
        async with pool(url) as db:
            await delivery.consume(db, delivery.Sweep())
            async with db.connection() as conn:
                with box.conn.transaction():
                    box.sql("select 1 from members where member_id = any(%s) for update", members)
                    assert await publish_pending(conn, redis) == 3
                assert box.sql(saved) == []
                [(first,), (second,), _] = box.sql("select outbox_id from outbox order by outbox_id")
                with psycopg.connect(url) as locker, locker.transaction(force_rollback=True):
                    if blocked == "member":
                        locker.execute("select 1 from members where member_id = %s for update", (box.member,))
                    else:
                        # 미커밋 고유 키와 충돌하면 SKIP LOCKED 이후 실제 INSERT에서 lock_timeout이 발생한다.
                        locker.execute(
                            "insert into notices (outbox_id, member_id, category, title, channel, result, recipient_dedupe_key)"
                            " values (%s, %s, 'CASE', '경합', 'APP', 'SENT', %s)", (first, box.member, expected[0][0]))
                    after = await events.repair_case_notices(conn, 0, 2)
                    assert after == second and box.sql(saved) == expected[1:2]
                    assert await events.repair_case_notices(conn, after, 2) == 0
                    assert box.sql(saved) == expected[1:]
                for _ in range(2):
                    assert await events.repair_case_notices(conn, 0, 2) == second
                    assert await events.repair_case_notices(conn, second, 2) == 0
                    assert box.sql(saved) == expected
                assert await publish_pending(conn, redis) == 0
            assert await sender.send_pending(db, AsyncMock()) == 0

    asyncio.run(run())
    assert len(redis.sent) == 3
    assert box.sql("select attempt_count, published_at is not null from outbox") == [(1, True)] * 3


def test_slow_reply_consumer_has_its_own_connection(url, monkeypatch):
    import worker_outbox
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(worker_outbox, "get_redis", lambda: None)
    started, published, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    connections = {}

    async def slow(db, sweep):
        async with db.connection() as conn:
            connections["consumer"] = conn.info.backend_pid
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    async def publish(conn, *_):
        await started.wait()
        connections["publisher"] = conn.info.backend_pid
        published.set()
        return 0

    async def run():
        worker = asyncio.create_task(worker_outbox.main())
        try:
            await asyncio.wait_for(published.wait(), 5)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    monkeypatch.setattr(worker_outbox.sender, "run", lambda: asyncio.sleep(60))
    monkeypatch.setattr(worker_outbox, "publish_pending", publish)
    monkeypatch.setattr(delivery, "consume", slow)
    asyncio.run(run())
    assert connections["consumer"] != connections["publisher"] and stopped.is_set()


@pytest.mark.parametrize("exit_mode", ["error", "return", "cancel"])
def test_worker_observes_reply_task_without_stopping_publisher(monkeypatch, caplog, exit_mode):
    import worker_outbox
    stopped = []

    async def replies():
        try:
            if exit_mode == "error":
                raise RuntimeError("비공개 본문")
            if exit_mode == "cancel":
                await asyncio.Event().wait()
        finally:
            stopped.append("replies")

    async def push():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append("push")

    async def publish(_):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        stopped.append("publisher")

    monkeypatch.setattr(delivery, "run", replies)
    monkeypatch.setattr(worker_outbox.sender, "run", push)
    monkeypatch.setattr(worker_outbox, "_publish", publish)
    monkeypatch.setattr(worker_outbox, "get_redis", lambda: None)
    asyncio.run(worker_outbox.main())
    assert sorted(stopped) == ["publisher", "push", "replies"]
    assert "비공개 본문" not in caplog.text
    if exit_mode == "cancel":
        assert stopped[0] == "publisher"
    else:
        assert "replies" in caplog.text or "예기치 않게 종료" in caplog.text
