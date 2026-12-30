"""접수된 일행 전용 호출이 승차 지점 하나에서 확정된 순서로 이어 달릴 때의 비용 근거 (#297). 읽고 계산만 하며 후보를 고르거나 저장하지 않는다.

순서와 하차 위치는 party_inputs가, 스냅샷·비용 버전·유효 시각은 넘겨받은 traffic_source(#400)가 정한다.
정차 사이는 앞 구간에 이어 달린 값만 쓴다. 그곳에서 새로 출발한 값은 돌아 나오는 시간이 빠져 다를 수 있다.
승차 지점에서 나가는 방향은 정하지 않으므로, 기사가 도착한 방향에 따라 달라지는 시간은 들어 있지 않다.
outcome은 READY, HELD다. READY도 쓰기 직전에 is_unchanged로 다시 대조하고, 그 뒤에 바뀌는 것은 결과를 쓰는 쪽이 잠그고 막아야 한다.
이어 달릴 길이 없다는 것은 버전과 기한으로 보증되지 않아 확정하지 않고 HELD의 CONTINUOUS_NO_ROUTE로만 알린다.
"""
import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import accumulate
from typing import Any

from psycopg import AsyncConnection
from psycopg.pq import TransactionStatus

from dispatch import party_inputs, planning
from dispatch import repository as repo
from dispatch.basis import canonical
from navigation import service as nav
from navigation.schemas import Pickup, RouteIn, RouteOut, RoutePoint

LEG = ("from", "to", "status", "distance_m", "duration_seconds", "route_cost_version", "valid_until")  # 방향마다 그대로 넘기는 #400의 값
TERMS = ("select c.wait_limit_at, k.ready_at, k.taxi_type, k.detour_limit, r.taxi_type as route_taxi_type, r.detour_limit as route_detour_limit,"
         " clock_timestamp() as now from calls c join call_conditions k using (call_id) join route_plans r on r.route_plan_id = c.route_plan_id"
         " where c.call_id = %s")


@dataclass(frozen=True)
class Basis:
    """다시 대조할 근거. body는 내보낸 결과를 굳힌 글이라 결과를 고치면 드러난다. 회원과 좌표가 들어 있어 출력에 보이지 않는다."""
    route: dict = field(repr=False)
    terms: dict = field(repr=False)
    source: Any = field(repr=False)
    body: str = field(repr=False)


class _Held(Exception):
    pass


class _Drive:
    """한 스냅샷으로 전체를 한 번만 달리고, #400이 방향마다 물으면 그 안의 구간으로 답한다."""

    def __init__(self, points: list[RoutePoint]) -> None:
        self.points = points
        self.whole: RouteOut | None = None
        self.costs: dict[tuple[str, str], tuple[int, int]] = {}  # (출발, 도착) → (m, 초)
        self._at: tuple = ()
        self._lock = asyncio.Lock()
        pickup, *stops = points
        self._pairs = {(_where(a), _where(b)): (a, b) for a, b in [*((pickup, stop) for stop in stops), *zip(stops, stops[1:])]}

    def queries(self) -> list[dict]:
        return [{"from": a.point_id, "to": b.point_id, "origin": {"lat": a.lat, "lng": a.lng}, "destination": {"lat": b.lat, "lng": b.lng}}
                for a, b in self._pairs.values()]

    async def calculate(self, req: RouteIn, snapshot: Any) -> RouteOut:
        """스냅샷이 없으면 길찾기가 그때그때의 교통을 쓰므로 계산하지 않는다."""
        pair = self._pairs.get((_where(req.origin), _where(req.destination)))
        if pair is None or req.waypoints or snapshot is None:
            return RouteOut(status="ERROR")
        async with self._lock:
            if self.whole is None:
                self._at = (snapshot, req.depart_at)
                self.whole = await _route(self.points, req.depart_at, snapshot)
        # 전체에 길이 없어도 어느 방향이 막혔는지는 모르므로 방향의 답으로 NO_ROUTE를 주지 않는다
        if self._at[0] is not snapshot or self._at[1] != req.depart_at or self.whole.status != "OK":
            return RouteOut(status="ERROR")
        start, stop = pair
        if start is self.points[0]:
            found = await _route([start, stop], req.depart_at, snapshot)
            if stop is self.points[1] and found.legs != self.whole.legs[:1]:
                return RouteOut(status="ERROR")
        else:
            leg = self.whole.legs[self.points.index(start)]
            found = RouteOut(status="OK", distance_meters=leg.distance_meters, duration_seconds=leg.duration_seconds, legs=[leg],
                             traffic_at=self.whole.traffic_at)
        if found.status == "OK":
            self.costs[start.point_id, stop.point_id] = (found.distance_meters, found.duration_seconds)
        return found

    def check(self, answers: Any, dropoff_ids: dict[str, str], now: datetime) -> dict:
        """모든 방향이 한 버전으로 한 번씩 왔고, 여기서 계산한 값 그대로인지. route_costs에 없는 방향별 버전과 기한은 route_legs로 넘긴다."""
        pairs = [(a.point_id, b.point_id) for a, b in self._pairs.values()]
        if not isinstance(answers, (list, tuple)) or len(answers) != len(pairs):
            raise planning.CostsUnavailable("MISSING")
        legs = [_leg(answer, now) for answer in answers]
        costs = planning.build_costs(pairs, legs, dropoff_ids, now)
        given, issued = ({(x["from"], x["to"]): (x["distance_m"], x["duration_seconds"]) for x in rows} for rows in (legs, costs["route_costs"]))
        if (given.keys() != set(pairs) or not given == issued == self.costs
                or any(leg["route_cost_version"] != costs["route_cost_version"] for leg in legs)):
            raise planning.CostsUnavailable("MISMATCH")
        return {**costs, "route_legs": legs, "valid_until": min(leg["valid_until"] for leg in legs)}


async def read(conn: AsyncConnection, call_id: str, pickup: Pickup, traffic_source: Callable) -> dict:
    """conn은 트랜잭션 밖이어야 하고, 계산하는 동안 트랜잭션을 열어 두지 않는다. pickup은 부르는 쪽이 쓸 수 있다고 확인한 지점 하나다.

    우회 한도를 넘는지는 여기서 거르지 않고 사람마다의 우회와 한도를 함께 준다.
    """
    ids = {"call_id": call_id, "pickup_point_id": pickup.pickup_point_id}
    started = time.monotonic()
    route, terms = await _look(conn, call_id, lambda: party_inputs.read_for_call(conn, call_id))
    try:
        if route["outcome"] != "READY":
            raise _Held(route["reason"])
        now = terms.pop("now")
        _check_terms(terms, now)
        call, _, people, _ = json.loads(route["basis"].body)
        drive = _Drive(_points(route, people, pickup))

        async def clock() -> datetime:
            """DB에서 읽은 시각에 흐른 시간을 더한다. 읽기 전부터 재므로 실제 시각보다 뒤처지지 않는다."""
            return now + timedelta(seconds=time.monotonic() - started)
        depart_at = max(now, terms["ready_at"])
        try:
            source = traffic_source(clock, terms["wait_limit_at"], calculate=drive.calculate)
            costs = drive.check(await source.legs(drive.queries(), depart_at), route["dropoff_ids"], await clock())
        except planning.CostsUnavailable:
            if drive.whole is None or drive.whole.status != "NO_ROUTE":
                raise _Held("COSTS_UNAVAILABLE") from None
            # 공급 실패·교통 교체·만료도 같은 예외로 오므로 길 없음으로 확정하지 않는다
            is_same = await _same_call_at(conn, route, terms) is not None
            raise _Held("CONTINUOUS_NO_ROUTE" if is_same else "NOT_CURRENT") from None
        reached = dict(zip((p.point_id for p in drive.points[1:]), accumulate(leg.duration_seconds for leg in drive.whole.legs)))
        found = {
            "outcome": "READY", "reason": None, **ids, **{k: route[k] for k in ("party_id", "route_plan_id", "route_version", "rep_id", "stops")},
            "call_version": call["version"], "dispatch_generation": call["dispatch_generation"], "wait_limit_at": terms["wait_limit_at"],
            "taxi_type": terms["taxi_type"], "detour_limit_seconds": terms["detour_limit"] * 60, "depart_at": depart_at, **costs,
            "distance_m": drive.whole.distance_meters, "duration_seconds": drive.whole.duration_seconds,
            "detour_seconds": {who: max(0, reached[stop] - drive.costs[pickup.pickup_point_id, stop][1]) for who, stop in route["dropoff_ids"].items()}}
        found["basis"] = Basis(route, terms, source, _seal(found))
        if not await is_unchanged(conn, found):
            raise _Held("NOT_CURRENT")
        return found
    except _Held as held:
        return {"outcome": "HELD", "reason": str(held), **ids}


async def is_unchanged(conn: AsyncConnection, found: dict) -> bool:
    """결과가 고쳐지지 않았고, 호출·경로·조건과 비용 버전이 그대로이며 마감과 비용 기한 전인지. READY가 아니면 언제나 False다. conn은 트랜잭션 밖이어야 한다.

    source의 시계는 처음 읽은 DB 시각에 흐른 시간을 더한 것이라 서버가 잠들면 뒤처진다. 그래서 기한은 지금 읽은 DB 시각으로도 본다.
    버전을 묻는 동안에도 기한이 지날 수 있어 답을 받은 뒤 한 번 더 본다. 그 뒤에는 기다리는 일이 없어야 한다.
    """
    if found["outcome"] != "READY":
        return False
    basis, body = found["basis"], _seal(found)
    if body is None or body != basis.body:
        return False
    started = time.monotonic()  # DB 시각을 읽기 전부터 재서 실제보다 뒤처지지 않는다
    now = await _same_call_at(conn, basis.route, basis.terms)
    if now is None:
        return False
    until = min(found["valid_until"], found["wait_limit_at"])

    def is_in_time() -> bool:
        return now + timedelta(seconds=time.monotonic() - started) < until
    if not is_in_time():
        return False
    try:
        if not await basis.source.is_current(found["route_cost_version"], found["valid_until"]):
            return False
    except planning.CostsUnavailable:
        return False
    return is_in_time()


async def _look(conn: AsyncConnection, call_id: str, work: Callable[[], Awaitable]) -> tuple[Any, dict | None]:
    """party_inputs가 읽는 것과 조건을 한 시점에서 읽는다. party_inputs의 트랜잭션은 이 안의 복구점이 되고, 같은 격리 수준을 다시 정하는 것은 허용된다."""
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError("conn은 트랜잭션 밖이어야 한다")
    async with party_inputs._one_moment(conn):
        return await work(), await repo.row(conn, TERMS, call_id)


async def _same_call_at(conn: AsyncConnection, route: dict, terms: dict) -> datetime | None:
    """호출·경로·조건이 그대로이고 마감 전이면 그것을 본 DB 시각, 아니면 None."""
    is_same, current = await _look(conn, route["call_id"], lambda: party_inputs.is_unchanged(conn, route))
    if not is_same or current is None:
        return None
    now = current.pop("now")
    return now if current == terms and now < terms["wait_limit_at"] else None


def _check_terms(terms: dict, now: datetime) -> None:
    """접수한 호출(P07)의 차종과 우회 한도는 전원이 확인한 경로(P06)의 것과 같아야 한다."""
    if None in terms.values():
        raise _Held("DATA_MISSING")
    if (terms["taxi_type"], terms["detour_limit"]) != (terms["route_taxi_type"], terms["route_detour_limit"]):
        raise _Held("CONDITION_MISMATCH")
    if now >= terms["wait_limit_at"]:
        raise _Held("WAIT_EXPIRED")


def _points(route: dict, people: list[dict], pickup: Pickup) -> list[RoutePoint]:
    """승차 지점과 확정된 순서의 하차 위치. ID나 좌표가 겹치면 어느 방향의 비용인지 가를 수 없어 보류한다."""
    if type(pickup.pickup_point_id) is not str or not pickup.pickup_point_id.strip():
        raise _Held("DATA_MISSING")
    dropoffs ={p["participant_id"]: p for p in people}
    points = [RoutePoint(point_id=pickup.pickup_point_id, lat=pickup.lat, lng=pickup.lng)]
    for stop in route["stops"]:
        who = stop["participant_ids"][0]
        points.append(RoutePoint(point_id=route["dropoff_ids"][who], lat=dropoffs[who]["lat"], lng=dropoffs[who]["lng"]))
    if len({p.point_id for p in points}) != len(points) or len({(p.lat, p.lng) for p in points}) != len(points):
        raise _Held("PICKUP_CONFLICT")
    return points


async def _route(points: list[RoutePoint], depart_at: datetime, snapshot: Any) -> RouteOut:
    """points를 차례로 이어 달린다. 구간의 방향·수·값·합이 요청과 어긋나면 ERROR로 바꾼다."""
    found = await nav.calculate_route(RouteIn(depart_at=depart_at, origin=points[0], waypoints=points[1:-1], destination=points[-1]), snapshot)
    if found.status != "OK":
        return RouteOut(status=found.status)
    meters, seconds = [leg.distance_meters for leg in found.legs], [leg.duration_seconds for leg in found.legs]
    is_whole = ([(leg.from_, leg.to) for leg in found.legs] == [(a.point_id, b.point_id) for a, b in zip(points, points[1:])]
                and all(type(n) is int and n >= 0 for n in meters + seconds)
                and (found.distance_meters, found.duration_seconds) == (sum(meters), sum(seconds)))
    return found if is_whole else RouteOut(status="ERROR")


def _leg(answer: Any, now: datetime) -> dict:
    """#400이 한 방향에 준 값을 고치지 않고 옮긴다. 빠지거나 모양이 다르거나 기한이 지난 값은 비용으로 쓰지 않는다."""
    if not isinstance(answer, dict) or any(k not in answer for k in LEG):
        raise planning.CostsUnavailable("MISSING")
    leg = {k: answer[k] for k in LEG}
    until = leg["valid_until"]
    is_usable = (all(type(leg[k]) is str for k in ("from", "to")) and leg["status"] == "OK" and leg["route_cost_version"]
                 and all(type(leg[k]) is int and leg[k] >= 0 for k in ("distance_m", "duration_seconds"))
                 and isinstance(until, datetime) and until.utcoffset() is not None and until > now)
    if not is_usable:
        raise planning.CostsUnavailable("MISMATCH")
    return leg


def _where(point: RoutePoint) -> tuple[str, float, float]:
    """좌표가 같아도 ID가 다르면 다른 곳이다."""
    return point.point_id, point.lat, point.lng


def _seal(found: dict) -> str | None:
    return canonical({k: _typed(v) for k, v in found.items() if k != "basis"})


def _typed(value: Any) -> list:
    """안쪽까지 형 이름을 붙인다. 붙이지 않으면 시각을 같은 글자의 문자열로 바꿔도 드러나지 않는다."""
    name = type(value).__name__
    if isinstance(value, dict):
        return [name, {f"{type(k).__name__}:{k}": _typed(v) for k, v in value.items()}]
    if isinstance(value, (list, tuple)):
        return [name, [_typed(v) for v in value]]
    return [name, value.isoformat() if isinstance(value, datetime) else value]
