"""방식 전환 이력을 최초 호출에 묶어 배차 성과를 분류한다 (#305). 읽기만 한다.

전환은 앞 호출이 MODE_CHANGED로 취소되고 후속의 parent_call_id가 그 호출일 때만 잇는다. 그 밖의 후속은 새 수요다.
구성 변경·연결 이상은 anomaly로만 남기고 분모에서 뺀다. 분모는 최초 호출 건수이며 참여 인원은 따로 센다.
"""
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from psycopg import AsyncConnection

from dispatch import repository as repo

HELD = ("CONFIRMED", "BOARDED", "COMPLETED", "NO_SHOW")  # 배정이 끝까지 유지된 상태
WAITING = ("REQUESTED", "PROVISIONAL")


@dataclass(frozen=True)
class Call:
    call_id: str
    parent_id: str | None
    status: str
    end_reason: str | None  # 마지막 취소 이력의 사유
    members: frozenset[str] = field(repr=False)
    requested_at: datetime
    assigned_at: datetime | None  # 마지막 확정 이력
    is_reserved: bool
    zone_id: str | None = None
    ended_at: datetime | None = None  # 마지막 취소·미배정 이력
    headcount: int | None = None  # 신청한 탑승 인원. 혼자 타기의 동승자처럼 회원이 아닌 사람도 센다


@dataclass(frozen=True)
class Demand:
    """최초 수요 하나. anomaly가 있으면 나머지 판정은 None이다."""
    first_call_id: str
    call_ids: tuple[str, ...]
    anomaly: str | None = None
    outcome: str | None = None  # ASSIGNED, ASSIGNMENT_CANCELED, UNASSIGNED, PENDING, CANCELED
    switches: int | None = None
    is_first_condition_success: bool | None = None
    is_final_assigned: bool | None = None
    is_success_after_switch: bool | None = None
    wait_seconds: int | None = None  # 배정된 즉시 호출만. 미배정은 0이 아니다
    is_reserved: bool | None = None
    people: int | None = None  # 최초 호출의 탑승 인원. 수요 예측(prediction/live.py)과 같은 기준이다
    unassigned_wait_seconds: int | None = None  # 배정 없이 끝난 즉시 호출의 실제 종료까지. 진행 중이면 None
    zone_moves: tuple[tuple[str | None, str | None], ...] = ()  # (이탈 구역, 유입 구역)
    requested_at: datetime | None = None  # 최초 호출의 접수 시각. 기간은 이 값으로 고른다


def summarize(demands: Iterable[Demand]) -> dict:
    """비율은 (분자, 분모)로 낸다. 분모는 예외를 뺀 최초 호출이고, 전환 후 성공은 그중 전환한 호출이다."""
    found = list(demands)
    normal = [d for d in found if not d.anomaly]
    switched = [d for d in normal if d.switches]
    return {
        "origins": len(normal), "people": sum(d.people for d in normal),
        "first_condition_success": (sum(d.is_first_condition_success for d in normal), len(normal)),
        "final_assigned": (sum(d.is_final_assigned for d in normal), len(normal)),
        "success_after_switch": (sum(d.is_success_after_switch for d in switched), len(switched)),
        "pending": sum(d.outcome == "PENDING" for d in normal), "exceptions": len(found) - len(normal),
        "success_wait_seconds": [d.wait_seconds for d in normal if d.wait_seconds is not None],
        "unassigned_wait_seconds": [d.unassigned_wait_seconds for d in normal if d.unassigned_wait_seconds is not None],
    }


async def summarize_period(conn: AsyncConnection, since: datetime, until: datetime) -> dict:
    """최초 호출을 [since, until)에 접수한 수요만 센다. 후속 호출이 기간에 들어와도 다시 세지 않는다."""
    if since.utcoffset() is None or until.utcoffset() is None:
        raise ValueError("since와 until에는 시간대가 있어야 한다")
    return summarize(d for d in classify(await read(conn, since, until)) if since <= d.requested_at < until)


def classify(calls: Iterable[Call]) -> list[Demand]:
    found, conflicts = {}, set()
    for c in calls:
        if found.setdefault(c.call_id, c) != c:
            conflicts.add(c.call_id)
    order = sorted(found.values(), key=lambda c: (c.requested_at, c.call_id))
    children: dict[str, list[Call]] = {}
    for c in order:
        if c.parent_id in found and _is_switched(found[c.parent_id]):
            children.setdefault(c.parent_id, []).append(c)
    linked = {c.call_id for group in children.values() for c in group}
    demands, seen = [], set()
    # 앞이 없는 호출에서 먼저 잇고, 남는 것은 순환이다
    for head in [c for c in order if c.call_id not in linked] + order:
        if head.call_id in seen:
            continue
        chain, waiting = [], [head]
        for c in waiting:
            if c.call_id not in seen:
                seen.add(c.call_id)
                chain.append(c)
                waiting.extend(children.get(c.call_id, []))
        demands.append(_judge(chain, found, children, conflicts, is_cycle=head.call_id in linked))
    return demands


def _is_switched(c: Call) -> bool:
    return (c.status, c.end_reason) == ("CANCELED", "MODE_CHANGED")


def _judge(chain: list[Call], found: dict, children: dict, conflicts: set, is_cycle: bool) -> Demand:
    ids = tuple(c.call_id for c in chain)
    if anomaly := _find_anomaly(chain, found, children, conflicts, is_cycle):
        return Demand(ids[0], ids, anomaly, requested_at=chain[0].requested_at)
    first, last, switches = chain[0], chain[-1], len(chain) - 1
    if last.status in HELD:
        outcome = "ASSIGNED"
    elif last.status in WAITING:
        outcome = "PENDING"
    elif last.status == "UNMATCHED":
        outcome = "UNASSIGNED"
    else:
        outcome = "ASSIGNMENT_CANCELED" if last.assigned_at else "CANCELED"
    done = outcome == "ASSIGNED"
    is_over = outcome in ("UNASSIGNED", "CANCELED") and not last.assigned_at  # 배정된 뒤 차량 고장 등으로 끝난 UNMATCHED는 뺀다
    moves = tuple((a.zone_id, b.zone_id) for a, b in zip(chain, chain[1:]) if a.zone_id != b.zone_id)
    return Demand(ids[0], ids, None, outcome, switches, done and switches == 0, done, done and switches > 0,
                  _seconds(first, last.assigned_at) if done else None, first.is_reserved, first.headcount or len(first.members),
                  _seconds(first, last.ended_at) if is_over else None, moves, first.requested_at)


def _seconds(first: Call, until: datetime | None) -> int | None:
    """최초 접수부터. 예약은 접수 시각이 대기 시작이 아니라 재지 않는다."""
    return None if first.is_reserved or until is None else int((until - first.requested_at).total_seconds())


def _find_anomaly(chain: list[Call], found: dict, children: dict, conflicts: set, is_cycle: bool) -> str | None:
    if conflicts.intersection(c.call_id for c in chain):
        return "CONFLICTING_HISTORY"
    if is_cycle:
        return "CYCLE"
    if any(len(children.get(c.call_id, [])) > 1 for c in chain):
        return "LINK_AMBIGUOUS"
    if chain[0].parent_id and chain[0].parent_id not in found or _is_switched(chain[-1]):
        return "LINK_MISSING"
    if any(not c.members or c.status in HELD and not c.assigned_at for c in chain):
        return "DATA_MISSING"
    if len(chain) > 1 and any(c.is_reserved for c in chain):
        return "RESERVED_SWITCH"
    if any(c.assigned_at for c in chain[:-1]):
        return "ASSIGNED_BEFORE_SWITCH"
    return "COMPOSITION_CHANGED" if len({(c.members, c.headcount) for c in chain}) > 1 else None


async def read(conn: AsyncConnection, since: datetime, until: datetime) -> list[Call]:
    """[since, until)에 접수한 호출과 그 앞뒤로 이어진 호출 전부. 기간 집계는 summarize_period가 최초 접수 시각으로 다시 고른다."""
    rows = await repo.rows(
        conn, "with recursive picked as (select call_id, parent_call_id from calls where requested_at >= %s and requested_at < %s"
        " union select c.call_id, c.parent_call_id from calls c join picked p on c.call_id = p.parent_call_id or c.parent_call_id = p.call_id)"
        " select c.call_id, c.parent_call_id as parent_id, c.status, c.requested_at, c.scheduled_at is not null as is_reserved,"
        " (select zone_id from call_conditions k where k.call_id = c.call_id) as zone_id,"
        " (select headcount from call_conditions k where k.call_id = c.call_id) as headcount,"
        " (select max(occurred_at) from call_events e where e.call_id = c.call_id and e.after_status in ('CANCELED', 'UNMATCHED')) as ended_at,"
        " (select reason from call_events e where e.call_id = c.call_id and e.after_status = 'CANCELED' order by occurred_at desc, event_no desc limit 1) as end_reason,"
        " (select max(occurred_at) from call_events e where e.call_id = c.call_id and e.after_status = 'CONFIRMED') as assigned_at,"
        " array(select member_id from party_members m where m.party_id = c.party_id and m.invite_status = 'ACCEPTED' and member_id is not null) as members"
        " from picked join calls c using (call_id) order by c.requested_at, c.call_id", since, until)
    return [Call(**{**r, "members": frozenset(r["members"])}) for r in rows]
