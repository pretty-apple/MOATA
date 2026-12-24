"""DB가 있어야 확인되는 규칙: Outbox, 중복 요청, 계정, 호출부터 결제까지. Postgres가 있어야 돈다 (DATABASE_URL)."""
import asyncio
import json
import os
import uuid
from pathlib import Path

import psycopg
import pytest

from core.http import ApiError
from core.idempotency import once
from core.outbox import add_event, publish_pending
from core.redis import STREAM_EVENTS

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture(scope="module")
def url():
    from alembic import command
    from alembic.config import Config
    base = os.environ["DATABASE_URL"]
    name = f"test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f"create database {name}")
    os.environ["DATABASE_URL"] = base.rsplit("/", 1)[0] + "/" + name
    try:
        command.upgrade(Config(str(Path(__file__).parents[1] / "alembic.ini")), "head")
        yield os.environ["DATABASE_URL"]
    finally:
        os.environ["DATABASE_URL"] = base
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f"drop database {name} with (force)")


class FakeRedis:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def publish(self, channel, text):
        if self.fail:
            raise ConnectionError("Redis 끊김")
        self.sent.append((channel, json.loads(text)))


def run(url, fn):
    async def main():
        async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
            return await fn(conn)
    return asyncio.run(main())


def test_outbox(url):
    async def go(conn):
        async with conn.transaction():
            await add_event(conn, "dispatch.assigned", "CALL", "call_1", {"이름": "값"}, state_version=7)
            await add_event(conn, "message.received", "SHIFT", "shift_1", {})
        with pytest.raises(ZeroDivisionError):  # 업무 처리가 취소되면 이벤트도 나가지 않는다
            async with conn.transaction():
                await add_event(conn, "never", "CALL", "call_1", {})
                1 / 0

        with pytest.raises(ConnectionError):
            await publish_pending(conn, FakeRedis(fail=True))
        r = FakeRedis()
        assert await publish_pending(conn, r) == 2  # 실패한 것이 그대로 남아 있다
        assert await publish_pending(conn, r) == 0  # 한 번 보낸 것은 다시 보내지 않는다
        cur = await conn.execute("select attempt_count, published_at is not null from outbox order by outbox_id")
        assert await cur.fetchall() == [(2, True), (1, True)]  # 첫 줄에서 한 번 실패했다
        return r.sent

    sent = run(url, go)
    assert [c for c, _ in sent] == [STREAM_EVENTS] * 2
    first, second = (e for _, e in sent)
    assert first.pop("event_id").startswith("evt_") and first.pop("occurred_at").endswith("Z")
    assert first == {"type": "dispatch.assigned", "scope": "CALL", "scope_id": "call_1", "state_version": 7, "data": {"이름": "값"}}
    assert (second["type"], second["state_version"]) == ("message.received", None)


def test_outbox_skips_same_dedupe_key(url):
    async def go(conn):
        for _ in range(2):
            await add_event(conn, "trip.ended", "CALL", "c", {}, dedupe_key="trip.ended:trip_1")
        assert await publish_pending(conn, FakeRedis()) == 1
    run(url, go)


def test_outbox_keeps_order_across_batches(url):
    async def go(conn):
        for n in range(5):
            await add_event(conn, "x", "CALL", "c", {"n": n})
        r = FakeRedis()
        assert [await publish_pending(conn, r, limit=2) for _ in range(4)] == [2, 2, 1, 0]
        return [e["data"]["n"] for _, e in r.sent]
    assert run(url, go) == [0, 1, 2, 3, 4]


def test_once_returns_first_result(url):
    calls = []

    async def work():
        calls.append(1)
        return {"call_id": f"call_{len(calls)}"}

    async def go(conn):
        key = uuid.uuid4()
        first = await once(conn, "mem_1", key, "POST /calls {a}", work)
        assert await once(conn, "mem_1", key, "POST /calls {a}", work) == first == {"call_id": "call_1"}
        with pytest.raises(ApiError) as e:
            await once(conn, "mem_1", key, "POST /calls {b}", work)
        assert (e.value.status_code, e.value.error) == (409, "IDEMPOTENCY_KEY_REUSED")
        assert await once(conn, "mem_2", key, "POST /calls {a}", work) == {"call_id": "call_2"}  # 남의 결과를 주지 않는다
    run(url, go)


def test_once_retries_after_failure(url):
    async def bad():
        raise ApiError(409, "ACTIVE_CALL_EXISTS", "진행 중인 호출이 있습니다.")

    async def good():
        return {"ok": True}

    async def go(conn):
        key = uuid.uuid4()
        with pytest.raises(ApiError):
            await once(conn, "mem_1", key, "x", bad)
        assert await once(conn, "mem_1", key, "x", good) == {"ok": True}
    run(url, go)


def test_once_when_two_requests_arrive_together(url):
    calls = []

    async def main():
        key = uuid.uuid4()

        async def slow():
            calls.append(1)
            await asyncio.sleep(0.3)
            return {"n": len(calls)}

        async def request():
            async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
                return await once(conn, "mem_1", key, "x", slow)
        return await asyncio.gather(*[request() for _ in range(5)])

    assert asyncio.run(main()) == [{"n": 1}] * 5
    assert len(calls) == 1


async def add_member(conn, phone):
    row = await (await conn.execute(
        "insert into members (phone, name, gender, birth_date) values (%s, '김윤서', 'FEMALE', '2001-03-15') returning member_id",
        (phone,))).fetchone()
    return row[0]


async def link_kakao(conn, member_id, kakao_id):
    await conn.execute(
        "insert into social_accounts (member_id, provider, provider_user_id) values (%s, 'KAKAO', %s)", (member_id, kakao_id))


def test_phone_is_unique_until_withdrawal(url):
    async def go(conn):
        first = await add_member(conn, "01011110001")
        assert first.startswith("mem_")
        with pytest.raises(psycopg.errors.UniqueViolation):
            await add_member(conn, "01011110001")
        with pytest.raises(psycopg.errors.CheckViolation):  # 탈퇴 시각 없이 탈퇴 상태만 남지 않는다
            await conn.execute("update members set status = 'WITHDRAWN' where member_id = %s", (first,))
        await conn.execute("update members set status = 'WITHDRAWN', withdrawn_at = now() where member_id = %s", (first,))
        assert await add_member(conn, "01011110001") != first  # 탈퇴한 번호로 다시 가입할 수 있다
    run(url, go)


def test_kakao_account_belongs_to_one_member(url):
    async def go(conn):
        a, b = await add_member(conn, "01011110002"), await add_member(conn, "01011110003")
        await link_kakao(conn, a, "kakao_1")
        with pytest.raises(psycopg.errors.UniqueViolation):
            await link_kakao(conn, b, "kakao_1")
    run(url, go)


@pytest.mark.parametrize("table, columns, values", [
    ("sessions", "refresh_token_hash, expires_at", "gen_random_uuid()::text, now() + interval '30 days'"),
    ("consent_events", "terms_code, terms_version, action", "'SERVICE', '1.0', 'AGREED'"),
])
def test_row_belongs_to_member_or_driver(url, table, columns, values):
    async def go(conn):
        member = await add_member(conn, f"0102222{len(table):04}")
        driver = (await (await conn.execute(
            "insert into drivers (phone, name, password_hash) values (%s, '김도현', 'x') returning driver_id",
            (f"0103333{len(table):04}",))).fetchone())[0]
        insert = f"insert into {table} (member_id, driver_id, {columns}) values (%s, %s, {values})"
        await conn.execute(insert, (member, None))
        await conn.execute(insert, (None, driver))
        for owners in [(None, None), (member, driver)]:
            with pytest.raises(psycopg.errors.CheckViolation):
                await conn.execute(insert, owners)
    run(url, go)


async def add(conn, table, **columns):
    """한 줄 넣고 첫 칸(기본 키)을 돌려준다."""
    names, marks = ", ".join(columns), ", ".join(["%s"] * len(columns))
    cur = await conn.execute(f"insert into {table} ({names}) values ({marks}) returning *", tuple(columns.values()))
    return (await cur.fetchone())[0]


def test_ride_from_call_to_payment(url):
    """ERD대로 한 건을 끝까지 넣고, 돈과 자리가 틀어지는 입력은 DB가 막는지 본다."""
    point, at = "SRID=4326;POINT(127.07 37.51)", "2026-12-24T22:00:00+09:00"
    fk, unique = psycopg.errors.ForeignKeyViolation, psycopg.errors.UniqueViolation

    async def go(conn):
        async def rejected(error, table, **columns):
            with pytest.raises(error):
                await add(conn, table, **columns)

        member = await add_member(conn, "01044440001")
        driver = await add(conn, "drivers", phone="01044440002", name="김도현", password_hash="x")
        vehicle = await add(conn, "vehicles", driver_id=driver, plate_number="서울12가3456", taxi_type="MEDIUM",
                            capacity=4, status="ACTIVE", registration_ref="r")
        application = await add(conn, "applications", driver_id=driver, vehicle_id=vehicle, type="SIGNUP", request_data="{}")
        registration = await add(conn, "registrations", vehicle_id=vehicle, application_id=application, plate="서울12가3456",
                                 taxi_type="MEDIUM", capacity=4, valid_from=at)
        other_vehicle = await add(conn, "vehicles", driver_id=driver, plate_number="서울12가9999", taxi_type="MEDIUM",
                                  capacity=4, status="ACTIVE", registration_ref="r")
        await rejected(fk, "shifts", driver_id=driver, vehicle_id=other_vehicle, registration_id=registration)  # 다른 차의 등록
        on_duty = dict(driver_id=driver, vehicle_id=vehicle, registration_id=registration)
        shift = await add(conn, "shifts", **on_duty)
        await rejected(unique, "shifts", **on_duty)  # 기사마다 진행 중인 근무는 하나

        venue = await add(conn, "event_venues", name="잠실종합운동장")
        zone = await add(conn, "zones", event_venue_id=venue, name="잠실역", location=point, status="OPEN")
        bay = await add(conn, "bays", zone_id=zone, bay_no="1", status="OPEN")
        policy = await add(conn, "fare_policies", policy_name="서울", version=1, region="서울", valid_from=at,
                           eligibility="{}", fare_rule="{}", driver_bonus=0)

        async def add_call(key):
            party = await add(conn, "parties", party_status="ACTIVE", mode="EXTERNAL_POOL")
            person = await add(conn, "party_members", party_id=party, member_id=member, role="REPRESENTATIVE", invite_status="ACCEPTED", invite_seq=1)
            call = await add(conn, "calls", party_id=party, policy_id=policy, origin=point, origin_name="잠실역", mode="EXTERNAL_POOL", payment_type="CARD", request_key=key)
            return person, call

        async def add_proposal():
            return await add(conn, "proposals", pickup_at=at, expires_at=at, status="REP_PENDING", route_plan="{}", entrance="1번 출구")

        (rider, call), (other_rider, other_call) = await add_call("k1"), await add_call("k2")
        proposal, other_proposal = await add_proposal(), await add_proposal()

        slot = dict(bay_id=bay, start_at=at, end_at="2026-12-24T22:05:00+09:00", seat_count=1, status="HELD", expires_at=at)
        held = await add(conn, "reservations", proposal_id=proposal, **slot)
        await rejected(psycopg.errors.ExclusionViolation, "reservations", proposal_id=other_proposal, **slot)
        await conn.execute("update reservations set status = 'RELEASED' where reservation_id = %s", (held,))
        await add(conn, "reservations", proposal_id=other_proposal, **slot)  # 놓은 자리는 다시 잡는다

        asked = dict(proposal_id=proposal, shift_id=shift, expires_at=at, decision="ACCEPTED")
        await add(conn, "driver_requests", attempt_no=1, **asked)
        await rejected(unique, "driver_requests", attempt_no=2, **asked)  # 한 제안은 기사 한 명만 수락한다

        trip = await add(conn, "trips", shift_id=shift, final_proposal_id=proposal, plate_shown="서울12가3456")
        await rejected(unique, "trips", shift_id=shift, final_proposal_id=other_proposal, plate_shown="서울12가3456")  # 근무마다 진행 중 운행은 하나
        await rejected(fk, "check_ins", call_id=call, proposal_id=proposal)  # 제안을 받은 적 없는 호출
        joined = dict(trip_id=trip, accepted_proposal_id=proposal, pin_ref="p")
        for c in (call, other_call):
            await rejected(fk, "trip_parties", call_id=c, **joined)  # 제안을 받은 적 없는 호출은 태우지 않는다
            await add(conn, "offer_parties", proposal_id=proposal, call_id=c, solo_est=15000, pooled_est=9000, detour=3, wait=5)
        shares = []
        for c, person in ((call, rider), (other_call, other_rider)):
            party = await add(conn, "trip_parties", call_id=c, **joined)
            ride = await add(conn, "trip_passengers", trip_party_id=party, participant_id=person)
            order = await add(conn, "orders", trip_party_id=party, policy_id=policy, base_fare=9000, final_fare=9000)
            shares.append((order, await add(conn, "order_shares", order_id=order, ride_id=ride, amount=9000, effective_amount=9000, basis="{}"), ride))

        await conn.execute("update trips set status = 'CANCELED' where trip_id = %s", (trip,))  # 재배차
        await add(conn, "offer_parties", proposal_id=other_proposal, call_id=call, solo_est=15000, pooled_est=9000, detour=3, wait=5)
        next_trip = await add(conn, "trips", shift_id=shift, final_proposal_id=other_proposal, plate_shown="서울12가3456")
        rejoined = dict(trip_id=next_trip, accepted_proposal_id=other_proposal, call_id=call, pin_ref="p2")
        await rejected(unique, "trip_parties", **rejoined)  # 앞 운행에서 빠져야 새 운행에 들어간다
        await conn.execute("update trip_parties set left_at = now() where trip_id = %s", (trip,))
        await add(conn, "trip_parties", **rejoined)

        stop = await add(conn, "trip_stops", trip_id=trip, sequence=1, kind="PICKUP", name="잠실역", location=point, status="ARRIVED")
        await rejected(fk, "trip_segments", trip_id=next_trip, from_stop_id=stop, sequence=1, rider_count=1)  # 다른 운행의 정차
        segment = await add(conn, "trip_segments", trip_id=trip, from_stop_id=stop, sequence=1, rider_count=2)

        said = dict(trip_id=trip, call_id=call, body="동문 앞이에요")
        await rejected(psycopg.errors.CheckViolation, "messages", sender_type="CUSTOMER", **said)  # 누가 보냈는지 있어야 한다
        await add(conn, "messages", sender_type="CUSTOMER", participant_id=rider, **said)

        (order, share, ride), (other_order, other_share, _) = shares
        await rejected(fk, "segment_shares", segment_id=segment, ride_id=ride, share_id=other_share, base_amount=1)  # 남의 분담금
        await add(conn, "segment_shares", segment_id=segment, ride_id=ride, share_id=share, base_amount=1)
        pay = dict(share_id=share, amount=9000, method="CARD", payment_type="INITIAL")
        await rejected(fk, "payments", order_id=other_order, attempt_no=1, idempotency_key="p1", **pay)  # 남의 주문에 붙이지 않는다
        payment = await add(conn, "payments", order_id=order, attempt_no=1, idempotency_key="p1", **pay)
        await rejected(unique, "payments", order_id=order, attempt_no=2, idempotency_key="p2", **pay)  # 결과를 모르면 다시 결제하지 않는다
        await conn.execute("update payments set status = 'FAILED' where payment_id = %s", (payment,))
        await rejected(unique, "payments", order_id=order, attempt_no=2, idempotency_key="p1", **pay)  # 같은 요청은 한 번만
        retry = await add(conn, "payments", order_id=order, attempt_no=2, idempotency_key="p2", status="APPROVED", **pay | {"payment_type": "RETRY"})
        replace = pay | dict(order_id=order, payment_type="REPLACEMENT", previous_payment_id=retry, status="APPROVED")
        await add(conn, "payments", attempt_no=3, idempotency_key="p3", **replace)
        await rejected(unique, "payments", attempt_no=4, idempotency_key="p4", **replace)  # 같은 승인을 두 번 교체하지 않는다

        task = await add(conn, "payment_tasks", payment_id=retry, kind="REFUND", amount=9000, requested_by_type="CUSTOMER",
                         reason="취소", request_key="t1")
        refund = dict(task_id=task, amount=9000, reason="취소", refund_key="r1")
        await rejected(fk, "refunds", payment_id=payment, **refund)  # 다른 결제의 작업
        await add(conn, "refunds", payment_id=retry, **refund)

        await rejected(psycopg.errors.CheckViolation, "sanctions", source_type="MANUAL", member_id=member, action="WARNING",
                       status="ACTIVE", reason="근거 없음")
        suspend = dict(source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="반복 취소")
        await rejected(psycopg.errors.CheckViolation, "sanctions", member_id=member, driver_id=driver, **suspend)
        await add(conn, "sanctions", driver_id=driver, **suspend)  # 기사도 조치 대상이다
    run(url, go)


async def one(conn, sql, *values):
    return await (await conn.execute(sql, values)).fetchone()


def test_spec_flows_that_start_before_the_other_side_is_known(url):
    """API 명세의 순서대로 넣는다: 서류가 신청보다, 초대가 상대의 회원 정보보다 먼저다."""
    check = psycopg.errors.CheckViolation

    async def go(conn):
        driver = await add(conn, "drivers", phone="01055550001", name="김도현", password_hash="x")
        await add(conn, "documents", driver_id=driver, kind="TAXI_LICENSE", storage_ref="s3")
        await add(conn, "applications", driver_id=driver, type="SIGNUP", request_data="{}")
        with pytest.raises(psycopg.errors.UniqueViolation):  # 심사 중에는 또 신청할 수 없다
            await add(conn, "applications", driver_id=driver, type="SIGNUP", request_data="{}")

        found = dict(kind="FOUND", category="LOST_ITEM", original="뒷좌석에 우산이 있어요")
        with pytest.raises(check):  # 접수자가 없다
            await add(conn, "cases", **found)
        await add(conn, "cases", driver_id=driver, **found)  # 기사도 접수할 수 있다

        party = await add(conn, "parties", party_status="ACTIVE", mode="PARTY_ONLY")
        invite = dict(party_id=party, role="MEMBER", invite_status="PENDING", invite_seq=2)
        with pytest.raises(check):  # 만료 시각 없는 초대
            await add(conn, "party_members", invite_channel="LINK", **invite)
        guest = await add(conn, "party_members", invite_channel="LINK", invite_expires_at="2030-01-01T00:00:00Z", **invite)
        found = await one(conn, "select participant_id from party_members where invitation_id = %s", guest.replace("ptc_", "inv_"))
        assert found == (guest,)
        with pytest.raises(check):  # 수락한 사람은 회원이어야 한다
            await conn.execute("update party_members set invite_status = 'ACCEPTED' where participant_id = %s", (guest,))
        member = await add_member(conn, "01055550002")
        await conn.execute("update party_members set invite_status = 'ACCEPTED', member_id = %s where participant_id = %s", (member, guest))
    run(url, go)


def test_solo_reservation_needs_no_pool_conditions(url):
    async def go(conn):
        at, point = "2026-12-27T14:30:00Z", "SRID=4326;POINT(127.07 37.51)"
        policy = await add(conn, "fare_policies", policy_name="예약", version=1, region="서울", valid_from=at, eligibility="{}", fare_rule="{}")
        calls = []
        for key, scheduled_at in (("now", None), ("later", at)):
            party = await add(conn, "parties", party_status="ACTIVE", mode="SOLO")
            calls.append(await add(conn, "calls", party_id=party, policy_id=policy, origin=point, origin_name="잠실", mode="SOLO",
                                   payment_type="CARD", scheduled_at=scheduled_at, request_key=key))
        ids = [(await one(conn, "select reservation_id from calls where call_id = %s", c))[0] for c in calls]
        assert ids == [None, calls[1].replace("call_", "rsv_")]  # 예약만 예약 ID가 있다
        await add(conn, "call_conditions", call_id=calls[1], ready_at=at, headcount=1, taxi_type="DELUXE")
        with pytest.raises(psycopg.errors.NotNullViolation):
            await add(conn, "call_conditions", call_id=calls[0], ready_at=at, headcount=1)
    run(url, go)
