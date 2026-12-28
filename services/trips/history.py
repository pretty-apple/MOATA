"""승객이 보는 이용 상세와 평가."""

from core.db import db
from core.http import ApiError
from payments.views import SHARE, TRIP_NO, build_money_sql, fetch_all
from trips.customer_schemas import ReviewIn

RIDE = f"""select t.trip_id, {TRIP_NO} as trip_no, t.status as trip_status, c.mode,
    c.payment_type, r.ride_id, r.boarded_at, r.alighted_at, d.driver_id,
    d.name as driver_name, v.model, v.taxi_type, v.color, t.plate_shown, o.solo_est,
    (select round(avg(w.rating), 1)::float from reviews w
       join trip_passengers p using (ride_id) join trip_parties using (trip_party_id)
       join trips x using (trip_id) join shifts using (shift_id)
       where shifts.driver_id = d.driver_id) as driver_rating
    from trips t join shifts s using (shift_id) join drivers d using (driver_id)
    join vehicles v on v.vehicle_id = s.vehicle_id
    join trip_parties y on y.trip_id = t.trip_id
    join offer_parties o on o.proposal_id = y.accepted_proposal_id
      and o.call_id = y.call_id
    join calls c on c.call_id = y.call_id
    join trip_passengers r on r.trip_party_id = y.trip_party_id
    join party_members m on m.participant_id = r.participant_id
    where t.trip_id = %s and m.member_id = %s and m.invite_status = 'ACCEPTED'"""


def _not_found() -> ApiError:
    return ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")


async def get_trip(member_id: str, trip_id: str) -> dict:
    """이용 상세. 요금은 정산이 끝난 뒤에 생긴다. 그 전에는 null이다."""
    async with db.connection() as conn:
        rides = await fetch_all(conn, RIDE, trip_id, member_id)
        if not rides:
            if await fetch_all(conn, "select 1 from trips where trip_id = %s", trip_id):
                raise ApiError(
                    403, "NOT_TRIP_PASSENGER", "본인이 이용한 운행만 볼 수 있습니다."
                )
            raise _not_found()
        ride = rides[0]
        shares = await fetch_all(
            conn,
            "select mine.*, (select final_fare from orders where order_id ="
            " mine.order_id) as final_fare_krw, w.approved - w.refunded as paid_krw"
            f" from ({SHARE} where s.ride_id = %s) mine cross join"
            f" {build_money_sql('p.share_id = mine.share_id')} w",
            ride["ride_id"],
        )
        reviews = await fetch_all(
            conn,
            "select rating, tags, comment, created_at from reviews where ride_id = %s",
            ride["ride_id"],
        )
    share = shares[0] if shares else {}
    paid = share.get("paid_krw", 0)
    if share.get("status") == "PAID" and ride["payment_type"] == "ON_SITE":
        paid = share["payable_amount_krw"]  # 기사에게 직접 냈다
    return {
        "trip_id": ride["trip_id"],
        "trip_no": ride["trip_no"],
        "trip_status": ride["trip_status"],
        "mode": ride["mode"],
        "boarded_at": ride["boarded_at"],
        "alighted_at": ride["alighted_at"],
        "driver": {
            "driver_id": ride["driver_id"],
            "display_name": ride["driver_name"][:1] + "**",
            "rating": ride["driver_rating"],
        },
        "vehicle": {
            "plate_number": ride["plate_shown"],
            "model": ride["model"],
            "taxi_type": ride["taxi_type"],
            "color": ride["color"],
        },
        "order_id": share.get("order_id"),
        "share_id": share.get("share_id"),
        "solo_fare_estimate_krw": ride["solo_est"],
        "party_final_fare_krw": share.get("final_fare_krw"),
        "my_share_amount_krw": share.get("effective_amount_krw"),
        "my_paid_amount_krw": paid,
        "review": reviews[0] if reviews else None,
    }


async def create_review(member_id: str, trip_id: str, body: ReviewIn) -> dict:
    """내린 승객이 결제까지 마친 운행을 한 번만 평가한다."""
    if body.rating is None:
        raise ApiError(400, "RATING_REQUIRED", "별점을 선택해 주세요.")
    async with db.connection() as conn, conn.transaction():
        rides = await fetch_all(
            conn,
            "select r.ride_id, s.status from trip_passengers r join trip_parties using"
            " (trip_party_id) join party_members m using (participant_id) left join"
            " order_shares s on s.ride_id = r.ride_id where trip_id = %s and"
            " m.member_id = %s and m.invite_status = 'ACCEPTED' and r.status ="
            " 'ALIGHTED'",
            trip_id,
            member_id,
        )
        if not rides:
            raise _not_found()
        ride = rides[0]
        if ride["status"] in (None, "UNPAID"):  # 정산 전이면 분담금이 아직 없다
            raise ApiError(
                409, "PAYMENT_NOT_COMPLETED", "결제를 마친 뒤 평가할 수 있습니다."
            )
        # 동시에 두 번 보내도 한 줄만 남는다
        created = await fetch_all(
            conn,
            "insert into reviews (ride_id, rating, tags, comment) values (%s, %s, %s,"
            " %s) on conflict (ride_id) do nothing returning rating, tags, comment,"
            " created_at",
            ride["ride_id"],
            body.rating,
            list(dict.fromkeys(body.tags)),
            body.comment or None,
        )
        if not created:
            raise ApiError(409, "REVIEW_ALREADY_EXISTS", "이미 평가했습니다.")
    return {"trip_id": trip_id, **created[0]}
