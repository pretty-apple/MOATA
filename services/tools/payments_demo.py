"""결제·정산을 눈으로 따라가 보는 시연.

가짜 운행을 만들고 정산, 결제, 재확인, 환불을 차례로 보여 준다.

    docker compose up -d --build
    docker compose stop worker-payments   # 워커가 먼저 처리하면 중간 모습이 안 보인다
    docker compose exec api python tools/payments_demo.py

화면으로 직접 결제해 보려면 (가짜 결제사와 포트원 모두):
    docker compose exec api python tools/payments_demo.py --page
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg

sys.path.insert(0, str(Path(__file__).parents[1]))
from core.config import database_url  # noqa: E402
from core.passwords import hash_now  # noqa: E402
from prediction.store import is_local  # noqa: E402

POINT = "SRID=4326;POINT(127.0731 37.5154)"
EXAMPLE = [{"민지": 1}, {"윤서": 2}, {"지호": 3}]


def new_phone():
    """0109는 같은 DB를 쓰는 다른 테스트와 도구가 비워 둔 번호대다."""
    return f"0109{uuid.uuid4().int % 10**7:07}"


def make_trip(
    conn,
    parties=EXAMPLE,
    fares=(18000, 6000, 1000),
    caps=(),
    payment_type="CARD",
    absent=(),
    is_interrupted=False,
):
    """끝난 가짜 운행.

    is_interrupted면 마지막 구간에서 중단됐다. parties는 일행마다 {이름: 몇 번째
    구간까지 탔는지}이고, 앞의 일행이 먼저 신청했다.
    """

    def add(table, on_conflict="", **columns):
        names, marks = ", ".join(columns), ", ".join(["%s"] * len(columns))
        row = conn.execute(
            f"insert into {table} ({names}) values ({marks}) {on_conflict} returning *",
            list(columns.values()),
        ).fetchone()
        return row and row[0]

    def add_person(table, **columns):
        """이미 쓰는 번호면 새 번호로 다시 넣는다."""
        skip = "on conflict (phone) where status <> 'WITHDRAWN' do nothing"
        while not (person := add(table, skip, phone=new_phone(), **columns)):
            pass
        return person

    now, tag = datetime.now(timezone.utc), uuid.uuid4().hex
    start = now - timedelta(minutes=40)

    with conn.transaction():
        driver = add_person(
            "drivers",
            name="가짜 기사",
            password_hash="x",
            status="ACTIVE",
        )
        plate = f"가짜{tag[:8]}"
        vehicle = add(
            "vehicles",
            driver_id=driver,
            plate_number=plate,
            taxi_type="LARGE",
            capacity=8,
            status="ACTIVE",
            registration_ref="demo",
            model="카니발",
            color="검은색",
        )
        application = add(
            "applications",
            driver_id=driver,
            vehicle_id=vehicle,
            type="SIGNUP",
            request_data="{}",
        )
        registration = add(
            "registrations",
            vehicle_id=vehicle,
            application_id=application,
            plate=plate,
            taxi_type="LARGE",
            capacity=8,
            valid_from=start,
        )
        shift = add(
            "shifts",
            driver_id=driver,
            vehicle_id=vehicle,
            registration_id=registration,
            duty_status="OFFLINE",
            online_at=start,
            offline_at=now,
        )
        proposal = add(
            "proposals",
            shift_id=shift,
            pickup_at=start,
            expires_at=start,
            status="CONFIRMED",
            route_plan="{}",
            entrance="동문",
        )
        trip = add(
            "trips",
            shift_id=shift,
            final_proposal_id=proposal,
            plate_shown=plate,
            started_at=start,
            ended_at=now,
            **(
                {"status": "INTERRUPTED", "interruption_reason": "VEHICLE_BREAKDOWN"}
                if is_interrupted
                else {"status": "COMPLETED"}
            ),
        )
        stops = [
            add(
                "trip_stops",
                trip_id=trip,
                sequence=i + 1,
                kind="DROPOFF" if i else "PICKUP",
                name=f"{i}번째 하차" if i else "잠실 동문",
                location=POINT,
                status="INTERRUPTED"
                if is_interrupted and i == len(fares)
                else "ARRIVED",
                arrived_at=now,
                meter_total=sum(fares[:i]),
            )
            for i in range(len(fares) + 1)
        ]
        policy = add(
            "fare_policies",
            policy_name=f"demo-{tag}",
            version=1,
            region="서울",
            valid_from=start,
            eligibility="{}",
            fare_rule="{}",
        )
        people = {}
        for n, party_of in enumerate(parties):
            mode = "EXTERNAL_POOL" if len(parties) > 1 else "PARTY_ONLY"
            party = add("parties", party_status="ACTIVE", mode=mode)
            call = add(
                "calls",
                party_id=party,
                policy_id=policy,
                origin=POINT,
                origin_name="잠실",
                mode=mode,
                payment_type=payment_type,
                status="COMPLETED",
                request_key=uuid.uuid4().hex,
                requested_at=start + timedelta(seconds=n),
                agreed_cap=caps[n] if n < len(caps) else None,
            )
            add(
                "offer_parties",
                proposal_id=proposal,
                call_id=call,
                solo_est=15000,
                pooled_est=9000,
                detour=0,
                wait=0,
            )
            joined = add(
                "trip_parties",
                trip_id=trip,
                accepted_proposal_id=proposal,
                call_id=call,
                pin_ref=uuid.uuid4().hex,
            )
            for i, (name, last) in enumerate(party_of.items()):
                member = add_person(
                    "members",
                    name=name,
                    gender="FEMALE",
                    birth_date="2001-03-15",
                )
                invited = (
                    {"invite_channel": "LINK", "invite_expires_at": now} if i else {}
                )
                participant = add(
                    "party_members",
                    party_id=party,
                    member_id=member,
                    role="MEMBER" if i else "REPRESENTATIVE",
                    invite_status="ACCEPTED",
                    invite_seq=i + 1,
                    **invited,
                )
                rode = name not in absent
                ride = add(
                    "trip_passengers",
                    trip_party_id=joined,
                    participant_id=participant,
                    pickup_stop_id=stops[0],
                    dropoff_stop_id=stops[last] if rode else None,
                    status="ALIGHTED" if rode else "NO_SHOW",
                )
                people[name] = SimpleNamespace(
                    name=name,
                    member=member,
                    ride=ride,
                    call=call,
                    last=last if rode else 0,
                )
        for i, fare in enumerate(fares):
            add(
                "trip_segments",
                trip_id=trip,
                from_stop_id=stops[i],
                to_stop_id=stops[i + 1],
                sequence=i + 1,
                meter_fare=fare,
                status="CLOSED",
                rider_count=sum(p.last > i for p in people.values()),
            )
    return SimpleNamespace(id=trip, driver=driver, people=people)


async def walk(trip, operator):
    from core.db import db
    from fares.service import settle_trip
    from payments import service, views
    from payments.schemas import CardChangeIn, CardIn, PaymentIn, RefundIn

    async def show(title):
        print(f"\n■ {title}")
        for p in trip.people.values():
            mine = await views.get_trip_receipt(p.member, trip.id)
            tries = ", ".join(
                f"{t['method_label']} {t['amount_krw']:,}원 {t['status']}"
                + (f"(환불 {t['refunded_krw']:,}원)" if t["refunded_krw"] else "")
                for t in mine["payments"]
            )
            print(
                f"  {p.name}  낼 금액 {mine['payable_krw']:>6,}원  {mine['status']:<6} "
                f" {tries or '결제 전'}"
            )

    async def pay(name, token):
        p = trip.people[name]
        card = await service.create_card(
            p.member, CardIn(billing_auth_key=token), uuid.uuid4(), "demo"
        )
        mine = await views.get_trip_receipt(p.member, trip.id)
        paid = await service.create_payment(
            p.member,
            mine["share_id"],
            PaymentIn(
                method_id=card["method_id"], confirmed_amount_krw=mine["payable_krw"]
            ),
            uuid.uuid4(),
            "demo",
        )
        return paid["payment_id"]

    await db.open()
    try:
        async with db.connection() as conn:
            await settle_trip(conn, trip.id)
        print("\n총 25,000원 = 1구간 18,000(3명) + 2구간 6,000(2명) + 3구간 1,000(1명)")
        await show("1. 정산: 탄 구간만 나눠 낸다")
        minji = await pay("민지", "fake-ok")
        await pay("윤서", "fake-decline")
        jiho = await pay("지호", "fake-timeout")
        await show("2. 결제: 민지 승인, 윤서 거절, 지호는 응답 없음(CHECKING)")
        await pay("윤서", "fake-ok")
        await show("3. 재결제: 실패한 윤서만 다시 낸다")
        await service.recheck_payment(jiho)
        await show(
            "4. 재확인: 결제사에 물어보니 지호는 이미 승인됐다. 다시 결제하지 않는다"
        )
        card = await service.create_card(
            trip.people["민지"].member,
            CardIn(billing_auth_key="fake-ok"),
            uuid.uuid4(),
            "demo",
        )
        await service.create_card_change(
            trip.people["민지"].member,
            minji,
            CardChangeIn(new_method_id=card["method_id"]),
            uuid.uuid4(),
            "demo",
        )
        await service.run_tasks()
        await show(
            "5. 카드 변경: 접수하면 워커가 새 카드로 승인받은 뒤 옛 승인을 취소한다"
        )
        async with db.connection() as conn:
            new, order_id, share_id = await (
                await conn.execute(
                    "select payment_id, order_id, share_id from payments where"
                    " previous_payment_id = %s",
                    (minji,),
                )
            ).fetchone()

        def refund(amount):
            return service.create_refund(
                operator,
                new,
                RefundIn(
                    type="PARTIAL",
                    amount_krw=amount,
                    order_id=order_id,
                    share_id=share_id,
                    reason="시연",
                ),
                uuid.uuid4(),
                "demo",
            )

        results = await asyncio.gather(
            refund(4000), refund(4000), return_exceptions=True
        )
        print("\n■ 6. 환불: 6,000원 결제에 4,000원 환불 두 건이 동시에 온다")
        for result in results:
            print("  접수" if isinstance(result, dict) else f"  거절: {result.message}")
        await service.run_tasks()
        await show("7. 끝난 모습")
    finally:
        await db.close()


def open_page():
    """로그인할 수 있는 승객과 낼 요금을 만든다. 정산은 worker-payments가 한다."""
    login, password = f"pay{uuid.uuid4().hex[:6]}", f"moata-{uuid.uuid4().hex[:10]}"
    with psycopg.connect(database_url()) as conn:
        # 외부 동승은 진짜 결제사로 청구하지 않아(fares/service.py) 혼자 탄 운행을 쓴다
        alone = {"parties": [{"민지": 1}], "fares": (6000,)}
        payer = make_trip(conn, **alone).people["민지"].member
        # 성공과 실패를 여러 번 해 볼 수 있게 세 건, 중단돼 보류된 것 한 건
        for example in (alone, alone, {**alone, "is_interrupted": True}):
            conn.execute(
                "update party_members set member_id = %s where member_id = %s",
                (payer, make_trip(conn, **example).people["민지"].member),
            )
        conn.execute(
            "insert into local_accounts (member_id, login_id, password_hash) values"
            " (%s, %s, %s)",
            (payer, login, hash_now(password)),
        )
    print(
        "승객 앱(apps/passenger)에서 로그인 → 내 정보 → 요금 결제\n아이디    "
        f" {login}\n비밀번호   {password}\n6,000원짜리 요금이 3건, 중단돼 보류된 요금이"
        " 1건이고, 몇 초 뒤 worker-payments가 정산하면 보여요"
    )


if __name__ == "__main__":
    if is_local(database_url()) and sys.argv[1:] == ["--page"]:
        sys.exit(open_page())
    if not is_local(database_url()) or os.getenv("FAKE_PG") != "1":
        sys.exit(
            "로컬에서만 쓸 수 있어요: docker compose exec api python"
            " tools/payments_demo.py"
        )
    with psycopg.connect(database_url()) as connection:
        made = make_trip(connection)
        admin = connection.execute(
            "insert into operators (auth_subject, password_hash, display_name, role)"
            " values (%s, 'x', '가짜 운영자', 'ADMIN') returning operator_id",
            (f"payments-demo-{uuid.uuid4().hex}",),
        ).fetchone()[0]
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(walk(made, admin))
