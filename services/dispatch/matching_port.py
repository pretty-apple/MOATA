"""매칭(A)과 배차(B)를 잇는 곳. 매칭이 부르는 함수(DispatchPort)와, B가 고른 후보를 매칭의 제안으로 만드는 propose가 있다.

기사 응답 API와 인계·만료를 되풀이하는 워커가 아직 없다. 그때까지 connect_dispatch로 연결하지 않는다.
"""
import asyncio
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch import group_rematch, rules, search, service
from dispatch.basis import canonical
from matching import proposals
from matching.engine import (
    Budget,
    Candidate,
    Job,
    JobResult,
    PartyPlan,
    Stop,
    Window,
    match_contract,
)

NO_SUPPLY = {"route_cost_version": None, "etas": {}}  # 도착 시각을 조회하지 못했다. 기사를 고르지 않고 미룬다


@dataclass(frozen=True)
class Selected:
    """제안할 선택 하나. 후보·칸·금액은 저장해 둔 작업과 견적에서 다시 읽는다. supply는 잠그기 전에 조회한 도착 시각이다."""
    job_id: str
    candidate_id: str
    quote_request_id: str
    quote_id: str
    supply: dict = field(repr=False)


class NotHeld(proposals.StaleCandidate):
    """배차가 확보하지 못했다. 매칭이 넣은 제안까지 되돌린 뒤 reply를 그대로 돌려준다."""

    def __init__(self, reply: dict):
        super().__init__(reply["error"] or reply["outcome"])
        self.reply = reply


class DispatchPort:
    """matching.proposals.Dispatch의 구현. 넘겨받은 연결만 쓰고 커밋하지 않는다."""

    async def hold(self, conn: AsyncConnection, proposal_id: str, candidate: Candidate, pickup_at: datetime, *, selected: Selected | None) -> proposals.Hold:
        if selected is None:  # 매칭은 근거 없이도 제안을 만들 수 있지만, 배차는 무엇을 골랐는지 알아야 확보한다
            raise NotHeld(service.rejected("OFFER_MISMATCH"))
        # 받은 후보를 그대로 기준으로 남기면 처음부터 틀린 값을 끝까지 알아채지 못한다. 저장해 둔 선택에서 다시 만들어 비교한다
        shown = await _load_shown(conn, selected)
        if shown and shown != candidate:
            raise NotHeld(service.rejected("OFFER_MISMATCH"))
        asked = await _load_quote(conn, selected)
        reply = await service.hold(conn, proposal_id, selected.job_id, selected.candidate_id, asked and asked["quote_body"], selected.supply,
                                   shown and shown.model_dump(mode="json"))
        if reply["outcome"] != "APPLIED":  # REPLAY여도 방금 넣은 제안은 남기면 안 된다
            raise NotHeld(reply)
        saved = await repo.row(conn, "select held_at, expires_at from dispatch_context join reservations using (proposal_id) where proposal_id = %s", proposal_id)
        return proposals.Hold(saved["held_at"], saved["expires_at"])

    async def is_held(self, conn: AsyncConnection, proposal_id: str) -> bool:
        return await service.is_held(conn, proposal_id)

    async def release(self, conn: AsyncConnection, proposal_id: str, reason: str, canceled: repo.Canceled | None = None) -> None:
        await service.release(conn, proposal_id, reason, canceled)

    async def request_driver(self, conn: AsyncConnection, proposal_id: str, version: int, *, supply: dict | None) -> None:
        reply = await service.request_first(conn, proposal_id, version, supply or NO_SUPPLY)
        if reply["outcome"] == "DEFERRED":
            raise proposals.HandoffDeferred(reply["error"])
        if reply["outcome"] == "REJECTED":
            raise proposals.HandoffClosed((reply["data"] or {}).get("detail", reply["error"]))


async def find_matches(conn: AsyncConnection, request: dict, load_state: Callable[[], Awaitable[dict]]) -> dict:
    """등록한 작업을 매칭에 계산시키고 B가 고른 결과를 한 번 저장한다. load_state는 선택에 쓸 최신 호출·차량·칸을 준다. 잠금을 쥐지 않고 부른다."""
    job = Job.model_validate_json(canonical(request))
    async with conn.transaction():
        now = await repo.clock(conn)
    budget = Budget(time.monotonic() + (job.deadline - now).total_seconds())
    answer = await asyncio.to_thread(match_contract, job, now, budget)
    started = time.monotonic()  # 답을 받은 때부터 고르는 시간을 잰다
    return await service.record_result(conn, _to_contract(job, answer), await load_state(), started)


def _to_contract(job: Job, answer: JobResult) -> dict:
    """계약 0.1의 이름으로 적은 응답. 매칭의 탈락 사유 가운데 계약에 이름이 따로 있는 두 가지만 바꾼다."""
    body = answer.model_dump(mode="json", by_alias=True)
    calls = {c.call_id: c for c in job.calls}
    for pair in body["rejected"]:
        if pair["reason"] == "EXCLUDED":
            pair["reason"] = "EXCLUDED_COMBINATION"
        elif pair["reason"] == "WINDOW_CLOSED" and not _share_window(*(calls[i] for i in pair["call_ids"])):
            pair["reason"] = "NO_COMMON_WINDOW"  # 겹치는 시간은 있지만 이미 지난 경우는 WINDOW_CLOSED로 둔다
    return body


def _share_window(a, b) -> bool:
    return any(max(x.boarding_window.from_, y.boarding_window.from_) < min(x.boarding_window.until, y.boarding_window.until)
               for x in a.pickup_candidates for y in b.pickup_candidates if x.pickup_point_id == y.pickup_point_id)


async def _load_shown(conn: AsyncConnection, selected: Selected) -> Candidate | None:
    """이 선택으로 두 대표에게 보여야 할 후보. 고르지 않은 것이면 None이고 service.hold가 이유를 답한다."""
    job = await repo.row(conn, "select * from dispatch_jobs where job_id = %s", selected.job_id)
    found = job and service.find_selected(job, selected.candidate_id)
    if not found:
        return None
    calls = await repo.rows(conn, "select call_id, requested_at from calls where call_id = any(%s)", [c["call_id"] for c in found[0]["calls"]])
    return to_candidate(job["request_body"], found[0], {c["call_id"]: c["requested_at"] for c in calls})


async def _load_quote(conn: AsyncConnection, selected: Selected) -> dict | None:
    return await repo.row(
        conn, "select * from dispatch_quotes where quote_request_id = %s and quote_id = %s and job_id = %s and candidate_id = %s for update",
        selected.quote_request_id, selected.quote_id, selected.job_id, selected.candidate_id)


async def propose(conn: AsyncConnection, selected: Selected) -> dict:
    """저장해 둔 선택 하나를 두 대표에게 제안한다. 제안·일행·확보가 모두 남거나 하나도 남지 않는다. 다시 부르면 먼저 만든 제안을 준다."""
    selected = deepcopy(selected)
    try:
        async with conn.transaction():
            return await _propose(conn, selected)
    except NotHeld as e:
        return e.reply
    except proposals.StaleCandidate as e:
        return service.rejected("STALE_CANDIDATE", {"detail": str(e)})


async def _propose(conn: AsyncConnection, selected: Selected) -> dict:
    await repo.lock(conn)
    job = await repo.row(conn, "select * from dispatch_jobs where job_id = %s for update", selected.job_id)
    if not job:
        return service.rejected("JOB_NOT_FOUND")
    asked = await _load_quote(conn, selected)
    if not asked:
        return service.rejected("REQUOTE")
    saved = await repo.row(conn, "select proposal_id, snapshot->>'quote_request_id' as quote_request_id from dispatch_context"
                                 " where job_id = %s and candidate_id = %s", selected.job_id, selected.candidate_id)
    if saved:
        if saved["quote_request_id"] != selected.quote_request_id:  # 다른 금액으로 이미 제안했다
            return service.rejected("REQUOTE")
        return service.result("REPLAY", service.held(await repo.load_proposal(conn, saved["proposal_id"])))
    found = service.find_selected(job, selected.candidate_id)
    if not found:
        return service.rejected("NOT_SELECTED")
    candidate, quote = found[0], asked["quote_body"]
    calls, now = await repo.load_calls(conn, [c["call_id"] for c in candidate["calls"]]), await repo.clock(conn)
    if error := rules.check_quote(candidate, rules.fare_parties(calls), quote, now):
        return service.rejected(error)
    if not group_rematch.can_propose(await search.waiting_groups(conn, selected.job_id), calls, selected.job_id):  # 고른 뒤 다른 작업이 맡았거나, 조를 유지할 호출이 됐다
        return service.rejected("STALE_CANDIDATE", {"detail": "지금은 새로 조합할 수 없는 호출이다"})
    place = await repo.row(conn, "select coalesce((select e.name from entrances e where e.zone_id = z.zone_id order by entrance_id limit 1), z.name) as entrance"
                                 " from zones z where zone_id = %s", candidate["zone_id"])
    if not place:
        return service.rejected("POLICY_MISSING")
    fares = {f["call_id"]: proposals.Quote(
        solo_est=f["solo_estimate_krw"], pooled_est=f["pooled_estimate_krw"], cap=f["offered_cap_krw"], route_plan_id=quote["route_plan_id"],
        route_plan_version=quote["route_plan_version"], expires_at=datetime.fromisoformat(quote["valid_until"])) for f in quote["parties"]}
    shown = to_candidate(job["request_body"], candidate, {i: c["requested_at"] for i, c in calls.items()})
    proposal_id = await proposals.create(conn, shown, fares, place["entrance"], datetime.fromisoformat(candidate["route_plan"]["pickup_at"]), selected=selected)
    if await search.is_rematch_over(conn, list(calls)):  # 잠금·칸을 기다리는 사이 재탐색 기한이 지났으면 방금 만든 것까지 모두 되돌린다
        raise proposals.StaleCandidate("상한 유지 재탐색 기한이 지났다")
    return service.result("APPLIED", service.held(await repo.load_proposal(conn, proposal_id)))


def to_candidate(request: dict, candidate: dict, requested_at: dict[str, datetime]) -> Candidate:
    """계약 0.1의 후보를 매칭이 제안에 쓰는 후보로 바꾼다. 다시 매칭하지 않고 저장해 둔 경로에서만 계산한다.

    requested_at은 DB의 접수 시각이다. 요청에는 초까지만 있어 그것으로 대기 시간을 세면 1초 어긋날 수 있다.
    """
    plan, spot = candidate["route_plan"], candidate["pickup_point_id"]
    pickup_at = datetime.fromisoformat(plan["pickup_at"])
    window = Window(start_at=candidate["boarding_window"]["from"], end_at=candidate["boarding_window"]["until"])
    sent, parties = {c["call_id"]: c for c in request["calls"]}, {p["party_id"]: p for p in request["party_snapshots"]}
    detours = {x["participant_id"]: x["detour_seconds"] for x in plan["passenger_times"]}
    # 매칭은 구간이 열린 뒤 승차까지의 시간을 제안할 때 더한다. 두 번 세지 않게 여기서 뺀다
    later = int((pickup_at - window.start_at).total_seconds())
    made, owner = [], {}
    for ref in candidate["calls"]:
        call = sent[ref["call_id"]]
        party = parties[call["party_id"]]
        people = party["participants"]
        owner |= {x["participant_id"]: call["call_id"] for x in people}
        made.append(PartyPlan(
            call_id=call["call_id"], party_id=party["party_id"], version=ref["version"], headcount=len(people),
            eligible=all(x["eligible"] for x in people), pool_consent=all(x["pool_consent"] for x in people),
            matching_group=f"{party['taxi_type']}:{people[0]['matching_group']}", requested_at=requested_at[call["call_id"]],
            walk_seconds=next(x["walk_seconds"] for x in call["pickup_candidates"] if x["pickup_point_id"] == spot),
            wait_seconds=int((pickup_at - requested_at[call["call_id"]]).total_seconds()) - later,
            detour_seconds=max(detours[x["participant_id"]] for x in people)))
    stops = [Stop(sequence=s["sequence"], point_id=s["stop_id"], call_ids=sorted({owner[i] for i in s["alight"]}),
                  arrival_seconds=int((datetime.fromisoformat(s["eta"]) - pickup_at).total_seconds())) for s in plan["stops"]]
    duration = sum(leg["duration_seconds"] for leg in plan["legs"])
    if timedelta(seconds=duration) != datetime.fromisoformat(plan["stops"][-1]["eta"]) - pickup_at:
        raise proposals.StaleCandidate("구간 시간의 합이 마지막 하차 시각과 다르다")
    return Candidate(
        candidate_id=candidate["candidate_id"], route_plan_id=candidate["route_plan_id"], route_plan_version=candidate["route_plan_version"],
        matching_group=made[0].matching_group, pickup_point_id=spot, headcount=candidate["seat_count"], window=window, pickup_at=pickup_at,
        duration_seconds=duration, distance_meters=sum(leg["distance_m"] for leg in plan["legs"]),
        max_detour_seconds=max(p.detour_seconds for p in made), total_wait_seconds=sum(p.wait_seconds for p in made), stops=stops, parties=made)
