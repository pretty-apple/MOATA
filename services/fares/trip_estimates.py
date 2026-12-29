"""운행 중 예상 요금. 계산하고 읽기만 한다. 저장은 부르는 쪽(운행 담당)이 한다."""

from typing import NamedTuple

from psycopg import AsyncConnection

from core.db import db
from dispatch import repository as repo
from fares.estimates import FareRule, meter_fare
from fares.quotes import find_route
from navigation.graph import LatLng
from navigation.schemas import Coordinate, RoutePoint


class NewDestination(NamedTuple):
    """fare_estimate_krw만 운행 전체 금액이다. 거리와 시간은 지금 위치부터 남은 값이다."""

    fare_estimate_krw: int
    remaining_meters: int
    remaining_seconds: int
    polyline: list[Coordinate]  # 승차 지점 → 지금 위치 → 새 목적지


async def estimate_new_destination(
    trip_id: str, position: LatLng, destination: LatLng
) -> NewDestination | None:
    """혼자 타고 가는 중에 목적지를 바꾸면 낼 예상 요금. 그런 운행이 아니면 None.

    한 번의 운행으로 보아 기본요금은 한 번만 들어간다. 실제로 달린 거리는 저장하지 않아
    승차 지점에서 지금 위치까지의 경로 거리로 대신한다. 시간은 출발한 뒤 실제로 지난
    시간에 남은 예상 시간을 더한다. 요금 정책은 호출할 때 것을, 심야 할증은 출발 시각을
    쓴다.

    경로 계산이 몇 초 걸릴 수 있으니 행을 잠그기 전에 부른다. 경로를 못 찾으면 422
    OUT_OF_SERVICE_AREA, 계산이 늦거나 실패하면 503 ROUTE_UNAVAILABLE이다.
    """
    async with db.connection() as conn:
        now = await repo.clock(conn)
        trip = await repo.row(
            conn,
            "select t.started_at, k.taxi_type, f.fare_rule,"
            " st_y(s.location::geometry) as lat, st_x(s.location::geometry) as lng"
            " from trips t join trip_parties p on p.trip_id = t.trip_id and p.left_at"
            " is null join calls c using (call_id) join call_conditions k using"
            " (call_id) join fare_policies f using (policy_id) join trip_stops s on"
            " s.trip_id = t.trip_id and s.kind = 'PICKUP' where t.trip_id = %s and"
            " t.status = 'IN_PROGRESS' and c.mode = 'SOLO'",
            trip_id,
        )
    if not trip:
        return None

    def point(name: str, place: LatLng) -> RoutePoint:
        return RoutePoint(point_id=name, lat=place[0], lng=place[1])

    route = await find_route(
        now,
        point("pickup", (trip["lat"], trip["lng"])),
        point("destination", destination),
        [point("vehicle", position)],
    )
    left = route.legs[-1]
    passed = max(0, round((now - trip["started_at"]).total_seconds()))
    meter = FareRule.model_validate(trip["fare_rule"]).meters[trip["taxi_type"]]
    fare = meter_fare(
        meter,
        route.distance_meters,
        passed + left.duration_seconds,
        trip["started_at"],
    )
    return NewDestination(
        fare, left.distance_meters, left.duration_seconds, route.polyline
    )


async def read_my_estimate(
    conn: AsyncConnection, trip_id: str, member_id: str
) -> int | None:
    """이 운행에서 내가 낼 예상 요금. 모르면 None.

    혼자 타기는 calls.fare_est를 먼저 쓴다. 예약할 때 확인한 금액이고, 목적지를 바꾸면
    새 금액으로 바뀐다. 없거나 같이 타면 배차 견적의 본인 몫이다. 예약료는 들어 있지
    않다.
    """
    found = await repo.row(
        conn,
        "select case when c.mode = 'SOLO' then c.fare_est end as fare_est,"
        " (select (s->>'estimate_krw')::int from"
        " jsonb_path_query(q.quote_body, '$.parties[*].shares[*]') s where"
        " s->>'participant_id' = m.participant_id limit 1) as share from trip_parties p"
        " join calls c using (call_id) join party_members m on m.party_id = c.party_id"
        " and m.invite_status = 'ACCEPTED' left join dispatch_context x on"
        " x.proposal_id = p.accepted_proposal_id left join dispatch_quotes q using"
        " (quote_id) where p.trip_id = %s and p.left_at is null and m.member_id = %s",
        trip_id,
        member_id,
    )
    if not found:
        return None
    return found["share"] if found["fare_est"] is None else found["fare_est"]
