"""잠실 테스트 카드로만 기존 결제 서비스를 호출하고, 최종 정산과 최초 견적을 따로 표시한다."""
from hashlib import sha256
from uuid import UUID

from core.db import db
from dispatch import repository as repo
from payments import pg, service, views
from payments.schemas import PaymentIn
from sumo_link.seed import SOLO, TEAM, FRIEND, DRIVER, check_local, ident


async def amounts(trip_id):
    async with db.connection() as conn:
        return await repo.rows(conn, """
            select m.member_id, m.name, b.method_id, s.share_id, s.status, s.effective_amount as amount,
                (party->>'solo_estimate_krw')::int as solo, (q.quote_body->>'estimated_income_krw')::int as estimate,
                (select max(meter_total) from trip_stops z where z.trip_id=t.trip_id) as meter
            from trips t join shifts f using(shift_id)
            join trip_parties a using(trip_id) join trip_passengers tp using(trip_party_id)
            join party_members b using(participant_id) join members m using(member_id)
            join order_shares s on s.ride_id=tp.ride_id
            join dispatch_context x on x.proposal_id=t.final_proposal_id join dispatch_quotes q using(quote_id)
            cross join jsonb_array_elements(q.quote_body->'parties') party
            where t.trip_id=%s and f.driver_id=%s and t.status='COMPLETED' and party->>'call_id'=a.call_id
            order by b.invite_seq, m.name""", trip_id, DRIVER)


async def settle(trip_id):
    check_local()
    rows = await amounts(trip_id)
    if not rows:
        return None
    if not pg.FAKE or any(row["member_id"] not in (SOLO, TEAM, FRIEND) or row["method_id"] != ident(row["member_id"])
                          for row in rows):
        raise ValueError("연습용 카드만 사용할 수 있습니다.")
    for row in rows:
        if row["status"] == "UNPAID":
            share = row["share_id"]
            body = PaymentIn(method_id=row["method_id"], confirmed_amount_krw=row["amount"])
            key = UUID(ident("pay-" + share))
            await service.create_payment(row["member_id"], share, body, key, sha256(body.model_dump_json().encode()).hexdigest())
    final = await amounts(trip_id)
    driver = await views.get_driver_fares(DRIVER, trip_id)
    return dict(estimate=rows[0]["estimate"], meter=rows[0]["meter"], driver=driver["total_fare_krw"],
                solo=sum(row["solo"] for row in final if row["member_id"] != FRIEND),
                people=[dict(name=row["name"], amount=row["amount"], paid=row["status"] == "PAID") for row in final])
