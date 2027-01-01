"""추천 원장. 계획 저장, 기사 응답, 만료·통제·실배차에 따른 종료를 zone_recommendations에 남긴다.

추천은 미리 이동하자는 제안이고 배차가 아니다. 운행·호출·근무 상태를 바꾸지 않으며 여기서 알림을 보내지 않는다.
넘겨받은 연결만 쓴다. 잠금 순서는 controls.locked를 따른다. 잠금을 기다리는 동안 바뀔 수 있는 것은 모두 잠근 뒤에 다시 읽는다.
"""
from datetime import timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules
from dispatch.zone_supply import NEED
from planning.contract import SLOT_SECONDS, PlanningError, check_document, fingerprint, parse
from planning.spatial import site_map
from planning.supply import calls, controls, fleet, places
from planning.supply.decide import COOLDOWN_SECONDS, Decision, decide

COOLDOWN = timedelta(seconds=COOLDOWN_SECONDS)
TRIES = 3
REASON = "행사 종료 뒤 승차 수요 예상"

# 배분(zone_allocations)에서 나온 추천도 함께 읽는다. 같은 차를 두 방식이 따로 부르면 안 된다
OPEN = """
    select recommendation_id as id, plan_id, driver_id, vehicle_id, shift_id, area_id as zone, zone_id, candidate_id, slot_at, status,
           expires_at, policy_revision from zone_recommendations where event_venue_id = %s and closed_at is null order by recommendation_id"""
CLOSE = """
    update zone_recommendations set status = %s, close_reason = %s, closed_at = %s, cooldown_until = %s
     where recommendation_id = %s and closed_at is null"""
# 실제 배차가 추천보다 우선한다. 추천한 뒤 운행이 생겼으면 그사이 취소됐어도 끝낸다.
# 계획이 멈춰 있어도 구간이 끝나고 한 구간이 더 지나면 수락한 차를 놓아준다
FINISHED = f"""
    select r.recommendation_id as id, case
             when exists (select 1 from trips t join shifts x using (shift_id) where (x.driver_id = r.driver_id or x.vehicle_id = r.vehicle_id)
                            and (t.status in ('ASSIGNED', 'IN_PROGRESS') or t.assigned_at >= r.created_at)) then 'ACTUAL_DISPATCH'
             when s.offline_at is not null then 'SHIFT_CLOSED'
             when r.status = 'OFFERED' and r.expires_at <= %(now)s then 'EXPIRED'
             when r.slot_at + interval '{SLOT_SECONDS * 2} seconds' <= %(now)s then 'WINDOW_END' end as reason
      from zone_recommendations r join shifts s using (shift_id) where r.event_venue_id = %(venue)s and r.closed_at is null"""
# 다른 장소나 배분에서 추천받은 차와 거절·무응답 유예 중인 차. 근무를 다시 열거나 행사장을 옮겨도 유예는 이어진다
BLOCKED = """
    select driver_id, vehicle_id, shift_id from zone_recommendations
     where closed_at is null and (event_venue_id <> %s or plan_id is null) or cooldown_until > %s"""


class _Lost(Exception):
    """고른 차를 잠그는 사이 쓸 수 없게 됐다. 잡은 잠금을 모두 풀고 다시 고른다."""


async def read_open(conn: AsyncConnection, venue_id: str) -> list[dict]:
    return [{**r, "slot": utc_z(r["slot_at"])} for r in await repo.rows(conn, OPEN, venue_id)]


async def read_control_version(conn: AsyncConnection, venue_id: str) -> int:
    return (await repo.row(conn, "select control_version from planning_controls where event_venue_id = %s", venue_id))["control_version"]


async def _close(conn: AsyncConnection, recommendation_id: str, reason: str, now) -> None:
    is_expired = reason == "EXPIRED"
    await conn.execute(CLOSE, ("EXPIRED" if is_expired else "CLOSED", reason, now, now + COOLDOWN if is_expired else None, recommendation_id))


async def apply_controls(conn: AsyncConnection, venue_id: str) -> int:
    """새 통제를 저장하고, 막혔거나 더는 쓸 수 없는 지점의 추천을 수락한 것까지 닫는다. 공급·예측 조회가 끊겨도 돈다."""
    async with controls.locked(conn, venue_id):
        now = await repo.clock(conn)
        saved = await controls.sync(conn, venue_id, now)
        found = await _find_stopped(conn, venue_id, await read_open(conn, venue_id), saved["blocks"], now)
        for r, reason in found:
            await _close(conn, r["id"], reason, now)
    return len(found)


async def _find_stopped(conn: AsyncConnection, venue_id: str, offers: list[dict], blocks, now) -> list[tuple[dict, str]]:
    curbs = await controls.read_curbs(conn, venue_id)
    stopped = [r for r in offers if controls.is_stopped(r["zone_id"], r["slot"], blocks, utc_z(now)) or controls.is_off_curb(r["candidate_id"], curbs)]
    rest = [r for r in offers if r["plan_id"] and r not in stopped]
    return [(r, "STOP_CONTROL") for r in stopped] + [(r, "PLACE_CHANGED") for r in await places.read_unready(conn, venue_id, rest)]


async def close_finished(conn: AsyncConnection, venue_id: str) -> int:
    """실배차·근무 종료·만료를 반영한다. 새 계획이나 공급 조회를 기다리지 않는다."""
    async with controls.locked(conn, venue_id):
        return await _close_ended(conn, venue_id, await repo.clock(conn))


async def _close_ended(conn: AsyncConnection, venue_id: str, now) -> int:
    found = await conn.execute(FINISHED, {"venue": venue_id, "now": now})
    ended = [(i, reason) for i, reason in await found.fetchall() if reason]
    for i, reason in ended:
        await _close(conn, i, reason, now)
    return len(ended)


async def publish(conn: AsyncConnection, doc: dict, supply: dict) -> tuple[dict, Decision]:
    """계획·목표·추천·재동의 질문을 한 트랜잭션에 저장한다. (저장한 zones 문서, 결정)

    계산하는 동안 통제나 지도가 바뀌었거나 더 새로운 계획이 있으면 아무것도 저장하지 않는다. 배차·취소된 호출은 빼고 저장한다.
    """
    context = check_document(doc, "zones")
    async with controls.locked(conn, context["venue_id"]):
        await _check_generation(conn, context)
        doc = await calls.drop_ended(conn, doc)
        for left in reversed(range(TRIES)):
            try:
                async with conn.transaction():
                    made, now = await _decide_locked(conn, doc, supply, can_retry=left > 0)
                    break
            except _Lost:
                continue
        await _save_run(conn, doc, fingerprint(doc))
        await _save_targets(conn, doc, made)
        await _save_offers(conn, doc, made, now)
        await calls.save_review(conn, doc, now)
    return doc, made


async def _check_generation(conn: AsyncConnection, context: dict) -> None:
    last = await repo.row(
        conn, "select max(generation) as generation, max(issued_at) as issued_at from planning_runs where event_venue_id = %s", context["venue_id"])
    if last["generation"] is not None and (context["generation"] <= last["generation"] or parse(context["issued_at"]) < last["issued_at"]):
        raise PlanningError("STALE_PLAN")


async def _decide_locked(conn: AsyncConnection, doc: dict, supply: dict, *, can_retry: bool) -> tuple[Decision, object]:
    """고를 차를 정해 잠근 뒤, 시각·통제·지도·자격을 다시 읽고 그 차들만으로 정한다.

    쓸 수 없게 된 차가 있으면 _Lost로 잠금을 풀고 다시 고른다. 잠근 채 다른 차를 더 잠그면 배차와 순서가 엇갈려 서로 기다린다.
    """
    context = doc["context"]
    venue_id = context["venue_id"]

    async def decide_now(able: set[str] | None) -> tuple[Decision, object]:
        now = await repo.clock(conn)
        await _close_ended(conn, venue_id, now)
        blocked = {i for r in await repo.rows(conn, BLOCKED, venue_id, now) for i in r.values()}
        if able is not None:
            blocked |= {d["shift_id"] for d in supply["drivers"]} - able
        book = [r for r in await read_open(conn, venue_id) if r["plan_id"]]
        return decide(doc, supply, book, utc_z(now), blocked=blocked), now

    now = await repo.clock(conn)
    usable = await _find_usable(conn, supply, now)
    chosen = {o["shift_id"] for o in (await decide_now(usable))[0].offers}
    await repo.lock_drivers(conn, sorted(chosen))
    await controls.lock_zones(conn, [s["dispatch_zone_id"] for row in doc["rows"] for s in row["selected"]])
    now = await repo.clock(conn)
    if (await controls.sync(conn, venue_id, now))["control_version"] != context["control_version"]:
        raise PlanningError("STALE_CONTROL")
    await _check_places(conn, doc)
    able = chosen & await _find_usable(conn, supply, now)
    if able != chosen and can_retry:
        raise _Lost
    return await decide_now(able)


async def _check_places(conn: AsyncConnection, doc: dict) -> None:
    """승인·정책·모양이 바뀌었거나 정차 칸이 모두 닫힌 지점이 있으면 이 계획은 지금의 지도가 아니다."""
    context = doc["context"]
    if await site_map.read_version(conn, context["venue_id"]) != context["map_version"]:
        raise PlanningError("STALE_MAP")
    for row in doc["rows"]:
        ready = await places.read_ready(conn, context["venue_id"], parse(row["start"]))
        if any(places.place_of(s["candidate_id"]) not in ready for s in row["selected"]):
            raise PlanningError("STALE_MAP")


async def _find_usable(conn: AsyncConnection, supply: dict, now) -> set[str]:
    """도착 시간을 계산한 뒤로도 빈 차이고 크게 움직이지 않은 근무."""
    drivers = {d["shift_id"]: d for d in await repo.load_drivers(conn)}
    return {d["shift_id"] for d in supply["drivers"] if (seen := drivers.get(d["shift_id"])) and rules.check_driver(NEED, seen, now) is None
            and fleet.is_still_there(d, seen)}


async def _save_run(conn: AsyncConnection, doc: dict, signature: str) -> None:
    c = doc["context"]
    await conn.execute("update planning_runs set is_published = false where is_published and event_venue_id = %s", (c["venue_id"],))
    await conn.execute(
        "insert into planning_runs (plan_id, event_venue_id, generation, forecast_id, control_version, map_version, model_version,"
        " fleet_id, signature, issued_at, valid_until, bucket_at, unplaced_teams, review_teams, later_teams)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (c["plan_id"], c["venue_id"], c["generation"], c["forecast_id"], c["control_version"], c["map_version"],
         c["model_version"], c["fleet_id"], signature, c["issued_at"], c["valid_until"], c["bucket_at"], len(doc["rows"][-1]["unplaced"]),
         len(doc["review"]), len(doc.get("later", []))))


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


async def _save_offers(conn: AsyncConnection, doc: dict, made: Decision, now) -> None:
    context = doc["context"]
    for r in made.closed:
        await _close(conn, r["id"], r["reason"], now)
    for r in made.moved:
        await conn.execute("update zone_recommendations set slot_at = %s, plan_id = %s, control_version = %s where recommendation_id = %s",
                           (r["slot"], context["plan_id"], context["control_version"], r["id"]))
    for r in made.kept:  # 도착 시간이 늘었으면 떠나야 할 때가 지난 뒤에 수락하지 못하게 만료도 당긴다
        await conn.execute("update zone_recommendations set plan_id = %s, control_version = %s, drive_seconds = %s, distance_meters = %s,"
                           " expires_at = least(expires_at, %s) where recommendation_id = %s and status = 'OFFERED'",
                           (context["plan_id"], context["control_version"], r["eta_sec"], r["distance_m"], r["leave_by"], r["id"]))
    for o in made.offers:
        o["id"] = (await repo.row(
            conn, "insert into zone_recommendations (plan_id, event_venue_id, shift_id, driver_id, vehicle_id, zone_id, area_id, candidate_id,"
            " slot_at, control_version, policy_revision, reasons, distance_meters, drive_seconds, created_at, expires_at)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning recommendation_id",
            context["plan_id"], context["venue_id"], o["shift_id"], o["driver_id"], o["vehicle_id"], o["dispatch_zone_id"],
            o["zone"], o["candidate_id"], o["slot"], context["control_version"], o["policy_revision"], [REASON], o["distance_m"], o["eta_sec"],
            now, o["expires_at"]))["recommendation_id"]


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
    async with controls.locked(conn, mine["event_venue_id"]):
        await repo.lock_drivers(conn, [mine["shift_id"]])
        await controls.lock_zones(conn, [mine["zone_id"]])
        r = await repo.row(conn, "select *, recommendation_id as id from zone_recommendations where recommendation_id = %s for update", recommendation_id)
        if r["status"] == decision:
            return decision
        if r["status"] != "OFFERED":
            raise PlanningError("EXPIRED" if r["status"] == "EXPIRED" else "CLOSED")
        failure = await _find_end(conn, r, decision)
        now = await repo.clock(conn)
        if not failure and now >= r["expires_at"]:
            failure = "EXPIRED"  # 위에서 확인하는 동안 시한이 지났다
        if failure:
            await _close(conn, recommendation_id, failure, now)
        elif decision == "ACCEPTED":
            await conn.execute("update zone_recommendations set status = 'ACCEPTED', responded_at = %s where recommendation_id = %s", (now, recommendation_id))
        else:
            await conn.execute("update zone_recommendations set status = 'DECLINED', responded_at = %s, closed_at = %s, close_reason = 'DECLINED',"
                               " cooldown_until = %s where recommendation_id = %s", (now, now, now + COOLDOWN, recommendation_id))
    if failure:  # 닫은 기록은 커밋한 뒤 알린다
        raise PlanningError("EXPIRED" if failure == "EXPIRED" else "CLOSED")
    return decision


async def _find_end(conn: AsyncConnection, r: dict, decision: str) -> str | None:
    """답을 받을 수 없는 이유. 추천은 남겨 두고 이 답만 거절할 때는 PlanningError다."""
    venue_id, now = r["event_venue_id"], await repo.clock(conn)
    found = await conn.execute(FINISHED + " and r.recommendation_id = %(id)s", {"venue": venue_id, "now": now, "id": r["id"]})
    if reason := (await found.fetchone())[1]:
        return reason
    offer = {**r, "slot": utc_z(r["slot_at"])}
    for _, reason in await _find_stopped(conn, venue_id, [offer], await controls.read_blocks(conn, venue_id, now), now):
        return reason
    if decision == "ACCEPTED":
        driver = await repo.load_driver(conn, r["shift_id"])
        refused = rules.check_driver(NEED, driver, now)
        if refused == "DRIVER_BUSY" and driver["asked_by"]:
            raise PlanningError("DRIVER_BUSY")
        if refused not in (None, "LOCATION_STALE"):  # 위치가 잠깐 끊긴 것은 자격과 다르다
            return refused
    return None
