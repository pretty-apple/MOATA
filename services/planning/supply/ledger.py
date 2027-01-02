"""추천 원장. 계획 저장, 기사 응답, 만료·통제·실배차에 따른 종료를 zone_recommendations에 남긴다.

추천은 미리 이동하자는 제안이고 배차가 아니다. 운행·호출·근무 상태를 바꾸지 않으며 여기서 알림을 보내지 않는다.
넘겨받은 연결만 쓴다. 잠금 순서는 controls.locked를 따른다. 잠금을 기다리는 동안 바뀔 수 있는 것은 모두 잠근 뒤에 다시 읽는다.
"""
import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules
from planning.contract import SLOT_SECONDS, PlanningError, check_document, fingerprint, parse
from planning.spatial import site_map
from planning.spatial.zones import count_capacity, refit
from planning.supply import calls, controls, fleet, places
from planning.supply.decide import COOLDOWN_SECONDS, Decision, decide

COOLDOWN = timedelta(seconds=COOLDOWN_SECONDS)
SLOT = timedelta(seconds=SLOT_SECONDS)
TRIES = 3
REASON = "행사 종료 뒤 승차 수요 예상"

# 배분(zone_allocations)에서 나온 추천도 함께 읽는다. 같은 차를 두 방식이 따로 부르면 안 된다
OPEN = """
    select recommendation_id as id, plan_id, driver_id, vehicle_id, shift_id, area_id as zone, zone_id, candidate_id, place_key, slot_at, slot_end, status,
           expires_at, policy_revision, seat_count, is_pool, taxi_type from zone_recommendations"""
# 잠긴 추천은 건너뛰고 다음 회차에 다시 한다. 한 건 때문에 나머지를 못 닫으면 안 된다
CLOSE = """
    update zone_recommendations r set status = case x.reason when 'EXPIRED' then 'EXPIRED' else 'CLOSED' end, close_reason = x.reason, closed_at = %s
      from (select o.recommendation_id, v.reason from unnest(%s::text[], %s::text[]) as v(id, reason)
              join zone_recommendations o on o.recommendation_id = v.id where o.closed_at is null for update of o skip locked) x
     where r.recommendation_id = x.recommendation_id returning r.recommendation_id"""
# 통제를 반영할 때는 지도를 읽지 않는다. 지도가 잘못됐거나 바뀌는 중이어도 막힌 곳의 추천은 닫는다
ENDS = "select recommendation_id as id, zone_id, slot_end from zone_recommendations where event_venue_id = %s and closed_at is null order by 1"
# 실제 배차가 추천보다 우선한다. 추천한 뒤 운행이 생겼으면 그사이 취소됐어도 끝낸다.
# 계획이 멈춰 있어도 구간이 끝나고 한 구간이 더 지나면 수락한 차를 놓아준다
FINISHED = f"""
    select r.recommendation_id as id, case
             when exists (select 1 from trips t join shifts x using (shift_id) where (x.driver_id = r.driver_id or x.vehicle_id = r.vehicle_id)
                            and (t.status in ('ASSIGNED', 'IN_PROGRESS') or t.assigned_at >= r.created_at)) then 'ACTUAL_DISPATCH'
             when s.offline_at is not null then 'SHIFT_CLOSED'
             when r.status = 'OFFERED' and r.expires_at <= %(now)s then 'EXPIRED'
             when r.slot_end + interval '{SLOT_SECONDS} seconds' <= %(now)s then 'WINDOW_END' end as reason
      from zone_recommendations r join shifts s using (shift_id) where r.event_venue_id = %(venue)s and r.closed_at is null"""
# 다른 장소나 배분에서 추천받은 차와 거절·무응답 유예 중인 차. 근무를 다시 열거나 행사장을 옮겨도 유예는 이어진다
BLOCKED = """
    select driver_id, vehicle_id, shift_id from zone_recommendations where closed_at is null and (event_venue_id <> %s or plan_id is null)
    union select driver_id, vehicle_id, shift_id from zone_recommendations where status in ('DECLINED', 'EXPIRED') and closed_at > %s"""
# 계획이 스스로 닫은 추천은 뺀다. 넣으면 계획이 다음 계획을 끝없이 부른다
ANSWERED = """
    select count(*) as answers, max(closed_at) as closed_at from zone_recommendations
     where event_venue_id = %s and created_at > clock_timestamp() - interval '1 hour'
       and (responded_at is not null or close_reason not in ('EXCESS', 'RECHECK', 'POLICY_CHANGED', 'WINDOW_END'))"""
# 로그인을 끊는 쪽은 기사 행을 잠그지 않기도 한다. 함께 잠가야 로그아웃한 기사에게 추천하지 않는다. 기사 다음에 잠그는 순서는 위치 저장과 같다
SESSIONS = """
    select 1 from sessions where driver_id in (select driver_id from shifts where shift_id = any(%s)) and revoked_at is null
     order by session_id for share"""
# 저장한 계획에 센 것 가운데 가장 먼저 끝나는 시각
DEADLINE = """
    select least(%s, (select min(expires_at) from zone_recommendations where plan_id = %s and status = 'OFFERED' and closed_at is null),
                 (select min(expires_at) from proposals where proposal_id = any(%s))) as until"""
# 마지막 쓰기를 기다리는 동안 시한이 지날 수 있어 저장하는 순간의 시각으로 다시 본다
ACCEPT = """
    update zone_recommendations set status = 'ACCEPTED', responded_at = %s where recommendation_id = %s and expires_at > clock_timestamp()"""
DECLINE = """
    update zone_recommendations set status = 'DECLINED', responded_at = %s, closed_at = %s, close_reason = 'DECLINED'
     where recommendation_id = %s and expires_at > clock_timestamp()"""


class _Lost(Exception):
    """고른 차가 잠근 차와 다르다. 잡은 잠금을 모두 풀고 새로 고른 차를 잠근다."""

    def __init__(self, chosen: set[str]):
        self.chosen = chosen


async def read_open(conn: AsyncConnection, venue_id: str) -> list[dict]:
    found = await repo.rows(conn, f"{OPEN} where event_venue_id = %s and closed_at is null order by created_at, vehicle_id", venue_id)
    return [{**r, "slot": utc_z(r["slot_at"])} for r in found]


async def read_signal(conn: AsyncConnection, venue_id: str) -> tuple[tuple, tuple]:
    """(통제와 지도, 호출과 기사의 응답). 앞의 것이 바뀌면 바로, 뒤의 것이 바뀌면 잠시 모아 다시 계산한다."""
    version = await repo.row(conn, "select control_version from planning_controls where event_venue_id = %s", venue_id)
    answered = await repo.row(conn, ANSWERED, venue_id)
    return ((version and version["control_version"], await site_map.read_signal(conn, venue_id)),
            (await calls.read_signal(conn, venue_id), *answered.values()))


async def _close(conn: AsyncConnection, reasons: Mapping[str, str], now: datetime) -> list[str]:
    """{추천: 사유}를 닫고 닫은 것을 준다."""
    found = await conn.execute(CLOSE, (now, list(reasons), list(reasons.values())))
    return [r[0] for r in await found.fetchall()]


async def _close_all(conn: AsyncConnection, venue_id: str, find: Callable[[AsyncConnection, datetime], Awaitable[dict]], *, is_map_read: bool = False) -> int:
    """find가 찾은 추천을 모두 닫는다. 시간 안에 다 못 닫으면 한 건씩 커밋한다. 통째로 되돌리기를 되풀이하면 하나도 닫지 못한다."""
    async def close_some(size: int | None) -> tuple[int, bool]:
        async with controls.locked(conn):
            if is_map_read:
                await controls.lock_map(conn)
            await controls.lock_venue(conn, venue_id)
            now = await repo.clock(conn)
            found = {i: reason for i, reason in (await find(conn, now)).items() if i not in tried}
            part = dict(list(found.items())[:size])
            tried.update(part)
            return len(await _close(conn, part, now)), len(part) < len(found)

    tried: set[str] = set()
    try:
        return (await close_some(None))[0]
    except PlanningError as e:
        if str(e) != "BUSY":
            raise
    tried.clear()
    count, is_left = 0, True
    while is_left:
        closed, is_left = await close_some(1)
        count += closed
    return count


async def apply_controls(conn: AsyncConnection, venue_id: str) -> int:
    """새 통제를 저장하고, 막혔거나 더는 쓸 수 없는 지점의 추천을 수락한 것까지 닫는다. 공급·예측 조회가 끊겨도 돈다."""
    async with controls.locked(conn):
        await controls.lock_venue(conn, venue_id)
        await controls.sync(conn, venue_id, await repo.clock(conn))

    async def find_stopped(conn, now):
        return await _find_stopped(conn, venue_id, now)

    async def find_lost(conn, now):
        return dict.fromkeys(await places.find_lost(conn, await site_map.read_places(conn, venue_id), await read_open(conn, venue_id)), "PLACE_CHANGED")
    return await _close_all(conn, venue_id, find_stopped) + await _close_all(conn, venue_id, find_lost, is_map_read=True)


async def close_finished(conn: AsyncConnection, venue_id: str) -> int:
    """실배차·근무 종료·만료를 반영한다. 새 계획이나 공급 조회를 기다리지 않는다."""
    async def find(conn, now):
        return await _find_finished(conn, venue_id, now)
    return await _close_all(conn, venue_id, find)


async def _find_stopped(conn: AsyncConnection, venue_id: str, now: datetime) -> dict[str, str]:
    blocks = await controls.read_blocks(conn, venue_id, now)
    return {r["id"]: "STOP_CONTROL" for r in await repo.rows(conn, ENDS, venue_id)
            if controls.is_stopped(controls.windows(blocks, r["zone_id"]), r["slot_end"], now)}


async def _find_ended(conn: AsyncConnection, venue_id: str, offers: Sequence[dict], found: Mapping, now: datetime) -> dict[str, str]:
    """{추천: 끝내야 하는 이유}. 종료 반복이 아직 닫지 못한 것을 확보나 제안으로 세지 않기 위해 계획과 수락도 같은 기준으로 본다."""
    return {**dict.fromkeys(await places.find_lost(conn, found, offers), "PLACE_CHANGED"), **await _find_stopped(conn, venue_id, now),
            **await _find_finished(conn, venue_id, now)}


async def _find_finished(conn: AsyncConnection, venue_id: str, now: datetime) -> dict[str, str]:
    found = await conn.execute(FINISHED, {"venue": venue_id, "now": now})
    return {i: reason for i, reason in await found.fetchall() if reason}


async def publish(conn: AsyncConnection, doc: dict, supply: dict, basis: Mapping) -> tuple[dict, Decision, bool]:
    """계획·목표·추천·재동의 질문을 한 트랜잭션에 저장한다. (저장한 zones 문서, 결정, 계산한 뒤 달라진 것이 있었는지)

    basis는 계산에 쓴 스냅샷 {start, centers, ledger, free, settings}다. 통제나 지도가 바뀌었거나 더 새로운 계획이 있으면
    아무것도 저장하지 않는다. 그사이 달라진 호출과 정차 칸은 빼고 저장한다.
    """
    context = check_document(doc, "zones")
    async with conn.transaction():  # 잠그지 않고 먼저 골라 잠글 차를 정한다
        chosen = _chosen((await _decide_now(conn, doc, supply, basis, None))["made"])
    async with controls.locked(conn):
        await controls.lock_plans(conn, context["venue_id"])
        await controls.lock_map(conn)
        await _check_generation(conn, context)
        await calls.lock(conn, calls.ids_in(doc))
        for left in reversed(range(TRIES)):
            try:
                async with conn.transaction():
                    now = await _decide_locked(conn, doc, supply, basis, chosen, can_retry=left > 0)
                    break
            except _Lost as e:
                chosen = e.chosen
        doc, made = now["doc"], now["made"]
        await _save_run(conn, doc, fingerprint(doc))
        await _save_targets(conn, doc, made)
        ending = now["ended"] | {c["id"]: c["reason"] for c in made.closed}
        if len(await _close(conn, ending, now["at"])) < len(ending):  # 잠겨 있어 닫지 못한 추천이 남았는데 새로 추천하면 한 자리에 두 대가 수락한다
            raise PlanningError("BUSY")
        await _save_offers(conn, doc, made, now["at"])
        await _save_calls(conn, made)
        await _save_idle(conn, context["plan_id"], made.near)
        await calls.save_review(conn, doc, now["map"], now["at"])
        pools = {p["pool_id"] for row in doc["rows"] for s in row["selected"] for p in s["parties"] if p.get("pool_id")}
        until = await repo.row(conn, DEADLINE, context["valid_until"], context["plan_id"], list(pools))
        if await repo.clock(conn) >= until["until"]:
            raise PlanningError("STALE_PLAN")  # 저장하는 동안 계획, 동승, 제안 가운데 하나의 시한이 지났다
    return doc, made, now["is_partial"]


def _chosen(made: Decision) -> set[str]:
    return {o["shift_id"] for o in made.offers}


async def _check_generation(conn: AsyncConnection, context: dict) -> None:
    last = await repo.row(
        conn, "select max(generation) as generation, max(issued_at) as issued_at from planning_runs where event_venue_id = %s", context["venue_id"])
    if last["generation"] is not None and (context["generation"] <= last["generation"] or parse(context["issued_at"]) < last["issued_at"]):
        raise PlanningError("STALE_PLAN")


async def _decide_locked(conn: AsyncConnection, doc: dict, supply: dict, basis: Mapping, chosen: set[str], *, can_retry: bool) -> dict:
    """고른 차와 구역을 잠근 뒤 다시 읽은 값으로 정한다.

    이미 추천했거나 지점에 와 있는 차도 함께 잠근다. 나머지 잠금을 기다리는 동안 위치나 자격이 바뀌면 확보를 잘못 센다.
    그 값으로 고른 차가 잠근 차와 다르면 _Lost로 잠금을 풀고 다시 잠근다. 잠근 채 더 잠그면 배차와 순서가 엇갈려 서로 기다린다.
    """
    context = doc["context"]
    offers = await read_open(conn, context["venue_id"])
    there = {d["shift_id"] for d in supply["drivers"] if d["state"] != "IDLE"}
    shifts = sorted({*chosen, *there, *(o["shift_id"] for o in offers)})
    await repo.lock_drivers(conn, shifts)
    await conn.execute(SESSIONS, (shifts,))
    drivers = await fleet.load(conn)  # 모든 근무를 읽어 오래 걸린다. 통제를 넣는 쪽이 기다리지 않게 구역보다 먼저 읽는다
    zones = [s["dispatch_zone_id"] for row in doc["rows"] for s in row["selected"]]
    await controls.lock_zones(conn, zones + [o["zone_id"] for o in offers])
    await controls.lock_venue(conn, context["venue_id"])
    if (await controls.sync(conn, context["venue_id"], await repo.clock(conn)))["control_version"] != context["control_version"]:
        raise PlanningError("STALE_CONTROL")
    now = await _decide_now(conn, doc, supply, basis, drivers)
    if _chosen(now["made"]) <= chosen:
        return now
    if can_retry:
        raise _Lost(_chosen(now["made"]))
    return await _decide_now(conn, doc, supply, basis, drivers, only=chosen)


async def _decide_now(conn: AsyncConnection, doc: dict, supply: dict, basis: Mapping, drivers: list[dict] | None, only: set[str] | None = None) -> dict:
    """지금의 호출·정차 칸·기사·추천으로 고친 문서와 결정. 쓰지 않는다. only가 있으면 그 근무에만 새로 추천한다."""
    context = doc["context"]
    venue_id = context["venue_id"]
    drivers = await fleet.load(conn) if drivers is None else drivers
    at, found = await repo.clock(conn), await site_map.read_places(conn, venue_id)
    blocks = await controls.read_blocks(conn, venue_id, at)
    _check_places(doc, found, blocks, at)
    latest = await calls.read_ledger(conn, venue_id, basis["start"], basis["centers"], found)
    gone = calls.find_gone(basis["ledger"], latest)
    # 이 계획이 태우는 일행의 제안만 빈 칸으로 센다. 계산하는 동안 새로 생긴 제안의 칸은 남의 자리다
    own = calls.proposals_of([c for c in basis["ledger"] if c["call"] not in gone])
    capacity = await _read_capacity(conn, doc, found, basis, own)
    refitted = refit(doc, gone, capacity, basis["settings"])
    blocked = {i for r in await repo.rows(conn, BLOCKED, venue_id, at - COOLDOWN) for i in r.values()}
    if only is not None:
        blocked |= {d["shift_id"] for d in supply["drivers"]} - only
    offered = await read_open(conn, venue_id)
    ended = await _find_ended(conn, venue_id, offered, found, at)
    # 지금 만료시킬 추천의 유예는 아직 저장 전이라 BLOCKED에 없다
    blocked |= {r[k] for r in offered if ended.get(r["id"]) == "EXPIRED" for k in ("driver_id", "vehicle_id", "shift_id")}
    book = [r for r in offered if r["plan_id"] and r["id"] not in ended]
    await _read_calls(conn, venue_id, book, latest)
    # 호출의 지점이 바뀌어도 도착 여부는 기사가 수락한 지점에서 잰다.
    destinations = {r["candidate_id"]: site_map.find(found, r["candidate_id"]) for r in book if r["status"] == "ACCEPTED"}
    # 지점이 바뀐 호출은 새 구간에 원래 목적지를 쓸 수 있는지도 확인한다. 같은 지점은 _check_places에서 확인했다.
    linked = {c: r for r in book if r["status"] == "ACCEPTED" and r["slot_end"] <= at for c in r.get("calls", ())}
    for row in refitted["rows"]:
        for site in row["selected"]:
            for party in site["parties"]:
                r = linked.get(party["id"])
                if not r or r["candidate_id"] == site["candidate_id"]:
                    continue
                begin = parse(row["start"])
                if (not places.is_ready(destinations[r["candidate_id"]], r["place_key"], begin, begin + SLOT)
                        or controls.is_stopped(controls.windows(blocks, r["zone_id"]), begin + SLOT, at)):
                    r.setdefault("blocked_slots", set()).add(row["start"])
    fresh = fleet.refresh(supply, refitted, drivers, at, basis["centers"], destinations)
    made = await asyncio.to_thread(decide, refitted, fresh, book, utc_z(at), blocked=blocked)  # 차가 많으면 오래 걸려 통제 반복을 멈추게 한다
    return {"doc": refitted, "made": made, "ended": ended, "at": at, "map": found,
            "is_partial": bool(gone) or refitted["rows"] != doc["rows"] or refitted["review"] != doc["review"]}


async def _read_calls(conn: AsyncConnection, venue_id: str, book: list[dict], latest: Sequence[dict]) -> None:
    """앞 구간 예약처럼 이번 계획에 없는 호출도 아직 기다리면 그 차의 몫이다."""
    if not book:
        return
    offers = {r["id"]: r for r in book}
    links = await repo.rows(conn, "select recommendation_id, call_id from planning_call_cars where recommendation_id = any(%s) order by call_id", list(offers))
    waiting = {c["call"] for c in latest if c["status"] != "ASSIGNED" and c["hold_state"] != "PAUSED"}
    outside = {r["call_id"] for r in links} - {c["call"] for c in latest}
    if outside:  # 구간 밖의 예약과 다른 행사장으로 옮긴 호출을 구분한다.
        waiting.update(c["call_id"] for c in await calls._read_calls(conn, venue_id) if c["call_id"] in outside
                       and c["status"] in ("REQUESTED", "PROVISIONAL") and c["hold_status"] != "PAUSED")
    for r in links:
        offer = offers[r["recommendation_id"]]
        if r["call_id"] in waiting:
            offer.setdefault("calls", []).append(r["call_id"])
        else:
            offer["has_departed"] = True


async def _save_calls(conn: AsyncConnection, made: Decision) -> None:
    if made.calls:
        await conn.execute("delete from planning_call_cars where recommendation_id = any(%s)", (list(made.calls),))
    for o in made.offers:
        made.calls[o["id"]] = o.pop("calls")
    links = {c: i for i, group in made.calls.items() for c in group}
    if links:
        await conn.execute("insert into planning_call_cars (call_id, recommendation_id) select unnest(%s::text[]), unnest(%s::text[])"
                           " on conflict (call_id) do update set recommendation_id = excluded.recommendation_id", (list(links), list(links.values())))


async def _save_idle(conn: AsyncConnection, plan_id: str, near: Collection[str] | None) -> None:
    """제시간에 닿는 빈 차 가운데 어느 행사장의 추천도 열려 있지 않은 수. 추천을 쉬는 차도 센다. 잴 지점이 없었으면 비워 둔다.

    추천을 닫고 저장한 뒤에 부른다.
    """
    booked = {r["vehicle_id"] for r in await repo.rows(conn, "select vehicle_id from zone_recommendations where closed_at is null")}
    idle = None if near is None else len(set(near) - booked)
    await conn.execute("update planning_runs set idle_taxi_count = %s where plan_id = %s", (idle, plan_id))


def _check_places(doc: dict, found: Mapping, blocks: Sequence, now: datetime) -> None:
    """승인·정책·모양이 바뀌었거나 막힌 지점이 있으면 이 계획은 지금의 지도가 아니다."""
    if found["map_version"] != doc["context"]["map_version"]:
        raise PlanningError("STALE_MAP")
    for row in doc["rows"]:
        begin = parse(row["start"])
        for s in row["selected"]:
            if not places.is_ready(site_map.find(found, s["candidate_id"]), site_map.place_key(s), begin, begin + SLOT):
                raise PlanningError("STALE_MAP")
            if controls.is_stopped(controls.windows(blocks, s["dispatch_zone_id"]), begin + SLOT, now):
                raise PlanningError("STALE_CONTROL")


async def _read_capacity(conn: AsyncConnection, doc: dict, found: Mapping, basis: Mapping, own: Sequence[str]) -> dict[tuple[int, str], int]:
    """지금 빈 칸으로 다시 센 지점별 대수. 계획을 만들 때와 같은 식을 쓴다."""
    capacity, settings = {}, basis["settings"]
    for slot, row in enumerate(doc["rows"]):
        free = await site_map.count_free(conn, [s["dispatch_zone_id"] for s in row["selected"]], basis["start"] + SLOT * slot, own)
        for s in row["selected"]:
            place = site_map.find(found, s["candidate_id"])
            bays = min(free.get(place["zone_id"], 0), place.get("bays", settings["bays"]))
            capacity[slot, s["candidate_id"]] = count_capacity(settings, bays, place["stop_seconds"], s["crowd"], place["waiting_people"])
    return capacity


async def _save_run(conn: AsyncConnection, doc: dict, signature: str) -> None:
    c = doc["context"]
    await conn.execute("update planning_runs set is_published = false where is_published and event_venue_id = %s", (c["venue_id"],))
    await conn.execute(
        "insert into planning_runs (plan_id, event_venue_id, generation, forecast_id, control_version, map_version, model_version,"
        " fleet_id, signature, issued_at, valid_until, bucket_at, unplaced_teams, review_teams, later_teams, unknown_cells)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (c["plan_id"], c["venue_id"], c["generation"], c["forecast_id"], c["control_version"], c["map_version"],
         c["model_version"], c["fleet_id"], signature, c["issued_at"], c["valid_until"], c["bucket_at"], len(doc["rows"][-1]["unplaced"]),
         len(doc["review"]), len(doc.get("later", [])), c["unknown_cells"]))


async def _save_targets(conn: AsyncConnection, doc: dict, made: Decision) -> None:
    supply = {(r["start"], r["candidate_id"]): r for r in made.rows}
    for row in doc["rows"]:
        for s in row["selected"]:
            have = supply[row["start"], s["candidate_id"]]
            await conn.execute(
                "insert into planning_targets (plan_id, slot_at, candidate_id, area_id, zone_id, vehicle_point, approach, team_count, people_count,"
                " confirmed_pairs, pair_savings, target_count, capacity, secured_count, pending_count)"
                " values (%s, %s, %s, %s, %s, st_setsrid(st_makepoint(%s, %s), 4326)::geography, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (doc["context"]["plan_id"], row["start"], s["candidate_id"], s["zone"], s["dispatch_zone_id"], *s["driver_point"], s["approach"],
                 s["teams"], sum(p["size"] for p in s["parties"]), s["confirmed_pairs"], s["pair_savings"], s["target_cars"], s["capacity"],
                 have["secured"], have["pending"]))


async def _save_offers(conn: AsyncConnection, doc: dict, made: Decision, now: datetime) -> None:
    context = doc["context"]
    keys = {s["candidate_id"]: site_map.place_key(s) for row in doc["rows"] for s in row["selected"]}
    for r in made.moved:
        await conn.execute("update zone_recommendations set slot_at = %s, slot_end = %s, seat_count = %s, is_pool = %s, taxi_type = %s, plan_id = %s,"
                           " control_version = %s where recommendation_id = %s", (
                               r["slot"], parse(r["slot"]) + SLOT, r["need"].seats, r["need"].is_pool, r["need"].taxi_type, context["plan_id"],
                               context["control_version"], r["id"]))
    for r in made.kept:  # 도착 시간이 늘었으면 떠나야 할 때가 지난 뒤에 수락하지 못하게 만료도 당긴다
        await conn.execute("update zone_recommendations set slot_at = %s, slot_end = %s, seat_count = %s, is_pool = %s, taxi_type = %s, plan_id = %s,"
                           " control_version = %s, drive_seconds = coalesce(%s, drive_seconds), distance_meters = coalesce(%s, distance_meters),"
                           " expires_at = least(expires_at, %s) where recommendation_id = %s and status = 'OFFERED'", (
                               r["slot"], parse(r["slot"]) + SLOT, r["need"].seats, r["need"].is_pool, r["need"].taxi_type, context["plan_id"],
                               context["control_version"], r["eta_sec"], r["distance_m"], r["until"], r["id"]))
    for o in made.offers:
        o["id"] = (await repo.row(
            conn, "insert into zone_recommendations (plan_id, event_venue_id, shift_id, driver_id, vehicle_id, zone_id, area_id, candidate_id, place_key,"
            " slot_at, slot_end, control_version, policy_revision, seat_count, is_pool, taxi_type, reasons, distance_meters, drive_seconds, created_at,"
            " expires_at) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning recommendation_id",
            context["plan_id"], context["venue_id"], o["shift_id"], o["driver_id"], o["vehicle_id"], o["dispatch_zone_id"], o["zone"], o["candidate_id"],
            keys[o["candidate_id"]], o["slot"], parse(o["slot"]) + SLOT, context["control_version"], o["policy_revision"], o["seat_count"], o["is_pool"],
            o["taxi_type"], [REASON], o["distance_m"], o["eta_sec"], now, o["expires_at"]))["recommendation_id"]


async def respond(conn: AsyncConnection, recommendation_id: str, driver_id: str, decision: str) -> str:
    """본인 추천의 수락·거절. 같은 답을 다시 보내면 처음 결과를 준다. 답하기 직전에 통제·지점·운행·기사 자격을 다시 본다.

    남의 추천과 없는 추천은 똑같이 NOT_FOUND다. 늦은 답은 EXPIRED, 이미 끝난 추천은 CLOSED다. 답하지 않은 배차 요청이 있으면
    추천을 그대로 두고 DRIVER_BUSY로 거절한다. 통제 버전이 달라도 이 지점이 멀쩡하면 받는다.
    """
    if decision not in ("ACCEPTED", "DECLINED"):
        raise PlanningError("DECISION")
    async with conn.transaction():  # 여기서 닫아야 아래에서 끝낸 기록이 오류를 알린 뒤에도 남는다
        mine = await repo.row(conn, "select event_venue_id, shift_id, zone_id from zone_recommendations where recommendation_id = %s and driver_id = %s",
                              recommendation_id, driver_id)
    if not mine:
        raise PlanningError("NOT_FOUND")
    async with controls.locked(conn):
        await controls.lock_map(conn)
        await repo.lock_drivers(conn, [mine["shift_id"]])
        await controls.lock_zones(conn, [mine["zone_id"]])
        await controls.lock_venue(conn, mine["event_venue_id"])
        r = await repo.row(conn, f"{OPEN} where recommendation_id = %s and driver_id = %s for update", recommendation_id, driver_id)
        if not r:
            raise PlanningError("NOT_FOUND")
        if r["status"] == decision:
            return decision
        if r["status"] != "OFFERED":
            raise PlanningError("EXPIRED" if r["status"] == "EXPIRED" else "CLOSED")
        failure = await _find_end(conn, mine["event_venue_id"], r, decision)
        now = await repo.clock(conn)
        if not failure and now >= r["expires_at"]:
            failure = "EXPIRED"  # 위에서 확인하는 동안 시한이 지났다
        if not failure and not (await repo.change(conn, ACCEPT, now, recommendation_id) if decision == "ACCEPTED" else
                                await repo.change(conn, DECLINE, now, now, recommendation_id)):
            failure, now = "EXPIRED", await repo.clock(conn)
        if failure:
            await _close(conn, {recommendation_id: failure}, now)
    if failure:  # 닫은 기록은 커밋한 뒤 알린다
        raise PlanningError("EXPIRED" if failure == "EXPIRED" else "CLOSED")
    return decision


async def _find_end(conn: AsyncConnection, venue_id: str, r: dict, decision: str) -> str | None:
    """답을 받을 수 없는 이유. 추천은 남겨 두고 이 답만 거절할 때는 PlanningError다."""
    now = await repo.clock(conn)
    if reason := (await _find_ended(conn, venue_id, [r], await site_map.read_places(conn, venue_id), now)).get(r["id"]):
        return reason
    if decision == "ACCEPTED":
        driver = await repo.load_driver(conn, r["shift_id"])
        need = {"proposal_id": None, "is_pool": bool(r["is_pool"]), "seat_count": r["seat_count"] or 1, "taxi_type": r["taxi_type"] or rules.TAXI_TYPE}
        refused = rules.check_driver(need, driver, now)
        if refused == "DRIVER_BUSY" and driver["asked_by"]:
            raise PlanningError("DRIVER_BUSY")
        if refused not in (None, "LOCATION_STALE"):  # 위치가 잠깐 끊긴 것은 자격과 다르다
            return refused
    return None
