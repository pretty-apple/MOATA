"""배차 워커가 기다리는 외부 동승 호출의 첫 제안을 시작한다 (#290). 재등록(reregistration)과 같은 시연용 보행·도로 공급을 쓴다.

짝과 승차 지점은 pool_sources로 고르고, 계산과 저장은 matching.first_offer.offer_guarded와 pipeline.offer에 맡긴다.
비용 버전은 API와 같은 설정값이다. 교통 스냅샷 ID는 프로세스마다 달라 그 값을 쓰면 기사 수락이 COST_CHANGED로 닫힌다.
"""
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from dispatch import pipeline, pool_sources, recovery, reregistration, search, service, solo_inputs
from dispatch import repository as repo
from dispatch import rules
from dispatch.route_cost_supply import TrafficSource, current_traffic, legs_source
from dispatch.solo_sources import roads, walker
from matching import first_offer
from navigation import service as navigation
from navigation import walking

log = logging.getLogger("uvicorn.error")
RETRY = timedelta(seconds=30)  # 제안하지 못한 짝을 다시 계산하기까지. 계산 한 번에 작업 5초를 써서 잦은 반복을 막는다
NEED = {"proposal_id": None, "is_pool": True, "seat_count": 2}  # 동승에 가장 적게 드는 좌석. 이 차도 없으면 어느 짝도 태울 수 없다
NO_CAR = {"NO_CANDIDATE", "NO_ARRIVAL", "NO_DRIVER"}  # 기사가 늘면 달라질 수 있는 실패
# 해제 기록이 남은 호출과 운행이 끝나 다시 찾는 호출은 재등록 회차가 맡는다
TARGETS = """
    select c.call_id from calls c where c.call_id = any(%s)
       and not exists (select 1 from trip_parties y where y.call_id = c.call_id)
       and not exists (select 1 from dispatch_events e where e.call_id = c.call_id and e.kind = %s and e.reason = c.dispatch_generation::text)
     order by c.requested_at, c.call_id"""


def venue_offers(connect, venue_id: str, version: str, *, find=walking.find_walk_route, calculate=navigation.calculate_route,
                 current=current_traffic) -> Callable[[], Awaitable[dict]]:
    """부를 때마다 기다리는 호출을 한 바퀴 돌고 {호출: 결과}를 준다. 상대가 없는 호출은 결과에 없고 다음 회차에 다시 본다."""
    walks = walker(find)
    tried: dict[tuple[str, ...], datetime] = {}  # {제안하지 못한 짝: 다시 볼 시각}. 잃어도 한 번 더 계산할 뿐이다
    waiting_for_car: set[tuple[str, ...]] = set()  # tried 가운데 태울 차를 찾지 못한 짝. 새 기사가 들어오면 쉬지 않고 다시 본다
    cars: set[str] = set()  # 앞 회차에 태울 수 있던 근무
    seen: dict[str, set[str]] = {}  # {대상: 어디까지 봤는지}. 지점이 없었거나 계산까지 간 상대다. 더 볼 상대가 없으면 비운다. 만료되지 않는다

    async def cost_version() -> str:
        return version

    async def usable(conn: AsyncConnection) -> Callable[[str, str], bool]:
        """대상과 상대를 같은 기준으로 거르고, 쉬고 있는 짝과 지나온 상대는 뺀다. 대상이 그사이 빠졌으면 상대가 없다."""
        now = await repo.clock(conn)
        for pair in [pair for pair, until in tried.items() if until <= now]:
            del tried[pair]
        waiting = set(await _targets(conn))
        for target in seen.keys() - waiting:
            del seen[target]
        return lambda target, other: ({target, other} <= waiting and tuple(sorted((target, other))) not in tried
                                      and other not in seen.get(target, ()))

    async def offer(target: str) -> dict | None:
        mark = time.monotonic()
        async with connect() as conn:
            snap = await pool_sources._read(conn, venue_id, [target], usable)
        now = snap["now"]
        places = pool_sources._places(snap, [target], await pool_sources._walk(walks, snap))
        if len(places) != 2:
            if len(partners := snap["partners"].get(target, ())) >= pool_sources.MAX_PARTNERS:
                seen.setdefault(target, set()).update(partners)  # 다음 회차는 그 뒤의 상대를 본다
            else:
                seen.pop(target, None)  # 끝까지 봤다. 다음 회차는 처음부터 본다
            return None
        pair = tuple(sorted(places))
        seen.setdefault(target, set()).update(set(places) - {target})  # 계산이 어떻게 끝나든 다음 방문은 뒤의 상대를 본다

        async def clock() -> datetime:
            """배차 잠금 안에서도 불려 연결을 쓰지 않는다. 저장 직전의 기한은 pipeline이 DB 시각으로 따로 본다."""
            return now + timedelta(seconds=time.monotonic() - mark)

        async def is_current(asked: str, valid_until: datetime) -> bool:
            return asked == version and await clock() < valid_until

        async def submit(*given, evidence) -> dict:
            """근거는 새로 읽은 것이라, 짝을 고른 뒤 풀렸다가 다시 기다리는 호출은 세대로 알아본다. 그 뒤의 변경은 저장 단계가 막는다."""
            if any(c["dispatch_generation"] != snap["calls"][c["call_id"]]["dispatch_generation"] for c in evidence.basis["calls"]):
                return service.rejected("CALL_RELEASED")
            return await pipeline.offer(connect, *given, evidence=evidence)

        until = min(snap["calls"][i]["wait_limit_at"] for i in pair)
        cost = TrafficSource(legs_source(roads(clock, version, until, calculate, current), cost_version, clock), cost_version, is_current)
        done = await first_offer.offer_guarded(connect, list(pair), _points(snap, places), walks=walks, cost=cost, submit=submit)
        replies = (done["data"] or {}).get("proposals") or []
        if not any(r["outcome"] in ("APPLIED", "REPLAY") for r in replies):
            errors = [done["error"]] if done["error"] else [r["error"] for r in replies] or ["NO_CANDIDATE"]
            tried[pair] = now + RETRY
            waiting_for_car.discard(pair)
            if NO_CAR.issuperset(errors):
                waiting_for_car.add(pair)
            log.warning("첫 동승 제안을 만들지 못함: %s", errors)
        return done

    async def fetch(after: str, limit: int) -> list[str]:
        async with connect() as conn:
            return await _targets(conn)

    async def has_car() -> bool:
        """동승을 태울 수 있는 기사가 있는지. 없으면 계산하지 않아, 막 들어온 기사를 재시도 시각까지 기다리게 하지 않는다."""
        nonlocal cars
        async with connect() as conn, conn.transaction():
            drivers, now = await repo.load_drivers(conn), await repo.clock(conn)
        before, cars = cars, {d["shift_id"] for d in drivers if not rules.check_driver(NEED, d, now)}
        if cars - before:
            for pair in waiting_for_car:
                tried.pop(pair, None)
            waiting_for_car.clear()
        return bool(cars)

    async def run() -> dict:
        if not await has_car():
            return {}
        # shortcut: 기다리는 호출마다 상대를 새로 찾는다. 대기가 수백 건이 되면 한 번 읽어 짝을 함께 고른다
        done, _ = await recovery.each(fetch, offer, str, "", 0)
        return done
    return run


async def _targets(conn: AsyncConnection) -> list[str]:
    async with conn.transaction():
        opened = (await search.waiting_groups(conn))["open"]
        return [r["call_id"] for r in await repo.rows(conn, TARGETS, opened, reregistration.RELEASED)]


def _points(snap: dict, places: dict[str, list[dict]]) -> list[dict]:
    """offer_guarded의 points. 두 사람 모두 응답을 마치고 걸어서 닿는 시각부터 연다. 지금부터 열면 동의를 기다리는 사이 늦는다."""
    start: dict[str, datetime] = {}
    for x in (x for found in places.values() for x in found):
        at, point = datetime.fromisoformat(x["boarding_window"]["from"]), x["pickup_point_id"]
        start[point] = max(at, start.get(point, at))
    return [{**{k: s["zone"][k] for k in ("pickup_point_id", *first_offer.POLICY)}, "open": [(start[s["zone"]["pickup_point_id"]], snap["until"])],
             "blocked": s["blocked"], "bays": [b["free"] for b in s["bays"]]}
            for s in solo_inputs._spaces(snap, snap["until"]) if s["zone"]["pickup_point_id"] in start]
