"""추천 원장. 계획 저장, 기사 응답, 만료·통제·실배차에 따른 종료를 zone_recommendations에 남긴다.

추천은 미리 이동하자는 제안이고 배차가 아니다. 운행·호출·근무 상태를 바꾸지 않으며 여기서 알림을 보내지 않는다.
넘겨받은 연결만 쓴다. 잠금 순서는 장소(controls.lock_venue) → 기사·근무(repo.lock_drivers) → 추천이다.
"""
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules
from dispatch.zone_supply import NEED
from planning.contract import PlanningError, check_document, fingerprint, parse
from planning.supply import controls
from planning.supply.decide import COOLDOWN_SECONDS, Decision, decide

COOLDOWN = timedelta(seconds=COOLDOWN_SECONDS)
REASON = "행사 종료 뒤 승차 수요 예상"

OPEN = """
    select recommendation_id as id, driver_id, vehicle_id, shift_id, area_id as zone, area_id, zone_id, candidate_id, slot_at, status,
           expires_at, policy_revision, replay_id from zone_recommendations
     where event_venue_id = %s and plan_id is not null and closed_at is null order by recommendation_id for update"""
CLOSE = """
    update zone_recommendations set status = %s, close_reason = %s, closed_at = %s, cooldown_until = %s
     where recommendation_id = %s and closed_at is null"""
# 실제 배차가 추천보다 우선한다. 운행이 생겼거나, 근무가 끝났거나, 재생이 끝난 추천을 찾는다
FINISHED = """
    select r.recommendation_id as id, case
             when exists (select 1 from trips t join shifts x using (shift_id) where t.status in ('ASSIGNED', 'IN_PROGRESS')
                            and (x.driver_id = r.driver_id or x.vehicle_id = r.vehicle_id)) then 'ACTUAL_DISPATCH'
             when s.offline_at is not null then 'SHIFT_CLOSED'
             when p.ended_at is not null then 'REPLAY_ENDED'
             when r.status = 'OFFERED' and r.expires_at <= %(now)s then 'EXPIRED' end as reason
      from zone_recommendations r join shifts s using (shift_id) left join event_replays p using (replay_id)
     where r.event_venue_id = %(venue)s and r.plan_id is not null and r.closed_at is null"""
# 다른 장소에서 추천받은 차와 거절·무응답 유예 중인 차. 근무를 다시 열어도 유예는 이어진다
BLOCKED = """
    select driver_id, vehicle_id, shift_id from zone_recommendations
     where plan_id is not null and (closed_at is null and event_venue_id <> %s or cooldown_until > %s)"""


async def read_open(conn: AsyncConnection, venue_id: str) -> list[dict]:
    return [{**r, "slot": utc_z(r["slot_at"])} for r in await repo.rows(conn, OPEN, venue_id)]


async def read_control_version(conn: AsyncConnection, venue_id: str) -> int:
    return (await repo.row(conn, "select control_version from planning_controls where event_venue_id = %s", venue_id))["control_version"]


async def _close(conn: AsyncConnection, recommendation_id: str, reason: str, now) -> None:
    is_expired = reason == "EXPIRED"
    await conn.execute(CLOSE, ("EXPIRED" if is_expired else "CLOSED", reason, now, now + COOLDOWN if is_expired else None, recommendation_id))


async def apply_controls(conn: AsyncConnection, venue_id: str) -> int:
    """새 통제를 저장하고 막힌 추천을 모두 닫는다. 수락한 추천도 닫는다. 공급·예측·지도 조회가 끊겨도 돈다."""
    async with conn.transaction():
        await controls.lock_venue(conn, venue_id)
        now = await repo.clock(conn)
        saved = await controls.sync(conn, venue_id, now)
        stopped = [r for r in await read_open(conn, venue_id) if controls.is_stopped(r, saved["blocks"], utc_z(now))]
        for r in stopped:
            await _close(conn, r["id"], "STOP_CONTROL", now)
    return len(stopped)


async def close_finished(conn: AsyncConnection, venue_id: str) -> int:
    """실배차·근무 종료·재생 종료·만료를 반영한다. 새 계획이나 공급 조회를 기다리지 않는다."""
    async with conn.transaction():
        await controls.lock_venue(conn, venue_id)
        return await _close_ended(conn, venue_id, await repo.clock(conn))


async def _close_ended(conn: AsyncConnection, venue_id: str, now) -> int:
    found = await conn.execute(FINISHED, {"venue": venue_id, "now": now})
    ended = [(i, reason) for i, reason in await found.fetchall() if reason]
    for i, reason in ended:
        await _close(conn, i, reason, now)
    return len(ended)


async def publish(conn: AsyncConnection, doc: dict, fleet: dict) -> Decision:
    """계획과 목표를 저장하고, 재생이면 추천까지 저장한다. 비교(SHADOW)에서는 추천을 남기지 않고 대수만 남긴다.

    계산하는 동안 통제가 바뀌었거나 더 새로운 계획이 있으면 아무것도 저장하지 않고 PlanningError다.
    """
    context = check_document(doc, "zones")
    venue_id, signature = context["venue_id"], fingerprint(doc)
    async with conn.transaction():
        await controls.lock_venue(conn, venue_id)
        now = await repo.clock(conn)
        saved = await controls.sync(conn, venue_id, now)
        if saved["control_version"] != context["control_version"]:
            raise PlanningError("STALE_CONTROL")
        await _check_generation(conn, context)
        is_replay = context["mode"] == "REPLAY"
        if is_replay and not await repo.row(conn, "select 1 from event_replays where replay_id = %s and event_venue_id = %s and ended_at is null for share",
                                            context["replay_id"], venue_id):
            raise PlanningError("REPLAY_ENDED")
        if is_replay:
            await _close_ended(conn, venue_id, now)  # 답이 늦은 추천을 제안 중으로 세지 않는다
        made, now = await _decide_locked(conn, doc, fleet, await read_open(conn, venue_id) if is_replay else [], is_replay)
        await _save_run(conn, doc, signature)
        await _save_targets(conn, doc, made)
        if is_replay:
            await _save_offers(conn, doc, made, now)
    return made


async def _check_generation(conn: AsyncConnection, context: dict) -> None:
    last = await repo.row(
        conn, "select max(generation) as generation, max(issued_at) as issued_at from planning_runs"
        " where event_venue_id = %s and mode = %s and replay_id is not distinct from %s", context["venue_id"], context["mode"], context["replay_id"])
    if last["generation"] is not None and (context["generation"] <= last["generation"] or parse(context["issued_at"]) < last["issued_at"]):
        raise PlanningError("STALE_PLAN")


async def _read_blocked(conn: AsyncConnection, venue_id: str, now) -> set[str]:
    return {i for r in await repo.rows(conn, BLOCKED, venue_id, now) for i in r.values()}


async def _decide_locked(conn: AsyncConnection, doc: dict, fleet: dict, book: list[dict], is_replay: bool) -> tuple[Decision, datetime]:
    """추천할 근무를 잠근 뒤 자격을 다시 본다. 그사이 배차됐거나 다른 장소에서 추천받은 차는 빼고 다시 고른다."""
    venue_id, lost = doc["context"]["venue_id"], set()
    while True:
        now = await repo.clock(conn)
        blocked = await _read_blocked(conn, venue_id, now) if is_replay else set()
        made = decide(doc, fleet, book, utc_z(now), blocked=blocked | lost)
        chosen = [o["shift_id"] for o in made.offers]
        if not is_replay or not chosen:
            return made, now
        await repo.lock_drivers(conn, chosen)
        now = await repo.clock(conn)
        blocked = await _read_blocked(conn, venue_id, now)
        able = {d["shift_id"] for d in await repo.load_drivers(conn)
                if rules.check_driver(NEED, d, now) is None and not blocked & {d["driver_id"], d["vehicle_id"], d["shift_id"]}}
        if not (gone := set(chosen) - able):
            return made, now
        lost |= gone


async def _save_run(conn: AsyncConnection, doc: dict, signature: str) -> None:
    c = doc["context"]
    await conn.execute("update planning_runs set is_published = false where is_published and event_venue_id = %s and mode = %s"
                       " and replay_id is not distinct from %s", (c["venue_id"], c["mode"], c["replay_id"]))
    await conn.execute(
        "insert into planning_runs (plan_id, event_venue_id, mode, replay_id, generation, forecast_id, control_version, map_version, model_version,"
        " fleet_id, signature, issued_at, valid_until, bucket_at, unplaced_teams, review_teams, later_teams)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (c["plan_id"], c["venue_id"], c["mode"], c["replay_id"], c["generation"], c["forecast_id"], c["control_version"], c["map_version"],
         c["model_version"], c["fleet_id"], signature, c["issued_at"], c["valid_until"], c["bucket_at"], len(doc["rows"][-1]["unplaced"]),
         len(doc["review"]), len(doc.get("later", []))))


async def _save_targets(conn: AsyncConnection, doc: dict, made: Decision) -> None:
    supply = {(r["start"], r["candidate_id"]): r for r in made.rows}
    for row in doc["rows"]:
        for s in row["selected"]:
            have = supply[row["start"], s["candidate_id"]]
            await conn.execute(
                "insert into planning_targets (plan_id, slot_at, candidate_id, area_id, zone_id, vehicle_point, approach, team_count, confirmed_pairs,"
                " pair_savings, target_count, capacity, secured_count, pending_count)"
                " values (%s, %s, %s, %s, %s, st_setsrid(st_makepoint(%s, %s), 4326)::geography, %s, %s, %s, %s, %s, %s, %s, %s)",
                (doc["context"]["plan_id"], row["start"], s["candidate_id"], s["zone"], s["dispatch_zone_id"], *s["driver_point"], s["approach"],
                 s["teams"], s["confirmed_pairs"], s["pair_savings"], s["target_cars"], s["capacity"], have["secured"], have["pending"]))


async def _save_offers(conn: AsyncConnection, doc: dict, made: Decision, now) -> None:
    context = doc["context"]
    for r in made.closed:
        await _close(conn, r["id"], r["reason"], now)
    for r in made.moved:
        await conn.execute("update zone_recommendations set slot_at = %s where recommendation_id = %s", (r["slot"], r["id"]))
    for r in made.kept:
        await conn.execute("update zone_recommendations set plan_id = %s, control_version = %s, drive_seconds = %s, distance_meters = %s"
                           " where recommendation_id = %s", (context["plan_id"], context["control_version"], r["eta_sec"], r["distance_m"], r["id"]))
    for o in made.offers:
        o["id"] = (await repo.row(
            conn, "insert into zone_recommendations (plan_id, event_venue_id, replay_id, shift_id, driver_id, vehicle_id, zone_id, area_id, candidate_id,"
            " slot_at, control_version, policy_revision, reasons, distance_meters, drive_seconds, created_at, expires_at)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning recommendation_id",
            context["plan_id"], context["venue_id"], context["replay_id"], o["shift_id"], o["driver_id"], o["vehicle_id"], o["dispatch_zone_id"],
            o["zone"], o["candidate_id"], o["slot"], context["control_version"], o["policy_revision"], [REASON], o["distance_m"], o["eta_sec"],
            now, o["expires_at"]))["recommendation_id"]


async def respond(conn: AsyncConnection, recommendation_id: str, driver_id: str, decision: str) -> str:
    """본인 추천의 수락·거절. 같은 답을 다시 보내면 처음 결과를 준다. 답하기 직전에 통제·운행·근무를 다시 본다.

    남의 추천과 없는 추천은 똑같이 NOT_FOUND다. 늦은 답은 EXPIRED, 이미 끝난 추천은 CLOSED로 거절한다.
    """
    if decision not in ("ACCEPTED", "DECLINED"):
        raise PlanningError("DECISION")
    failure = None
    async with conn.transaction():
        mine = await repo.row(conn, "select event_venue_id from zone_recommendations where recommendation_id = %s and driver_id = %s"
                                    " and plan_id is not null", recommendation_id, driver_id)
        if not mine:
            raise PlanningError("NOT_FOUND")
        await controls.lock_venue(conn, mine["event_venue_id"])
        r = await repo.row(conn, "select * from zone_recommendations where recommendation_id = %s", recommendation_id)
        await repo.lock_drivers(conn, [r["shift_id"]])
        now = await repo.clock(conn)
        if r["status"] == decision:
            return decision
        if r["status"] != "OFFERED":
            raise PlanningError("EXPIRED" if r["status"] == "EXPIRED" else "CLOSED")
        failure = await _find_end(conn, r, now)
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


async def _find_end(conn: AsyncConnection, r: dict, now) -> str | None:
    blocks = await controls.read_blocks(conn, r["event_venue_id"], now)  # 저장된 사본보다 1초라도 새로운 통제를 본다
    if controls.is_stopped({**r, "slot": utc_z(r["slot_at"])}, blocks, utc_z(now)):
        return "STOP_CONTROL"
    found = await conn.execute(FINISHED + " and r.recommendation_id = %(id)s", {"venue": r["event_venue_id"], "now": now, "id": r["recommendation_id"]})
    return (await found.fetchone())[1]
