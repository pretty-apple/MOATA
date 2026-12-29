"""D06에 보일 제안의 인원과 하차지가 온전한지 확인한다 (#346). 잠그지 않고 읽기만 하며, engine_adapter 연결은 #278 병합 뒤다.

단독 호출은 대표 한 명에 실인원 여러 명을 저장하므로 좌석을 참여자 수와 비교하지 않고 확보 때와 같은 rules.check_group으로 본다.
"""
from collections.abc import Mapping

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch import rules

PEOPLE = """
    select c.call_id, c.mode, k.headcount, k.taxi_type, m.participant_id, m.role, m.dropoff_address, m.dropoff::text as dropoff, a.status
      from offer_parties o join calls c using (call_id)
      left join call_conditions k on k.call_id = c.call_id
      join party_members m on m.party_id = c.party_id and m.invite_status = 'ACCEPTED'
      join members a on a.member_id = m.member_id
     where o.proposal_id = %s order by c.call_id, m.participant_id"""
HELD = "select seat_count from reservations where proposal_id = %s"


async def read(conn: AsyncConnection, proposal_id: str) -> tuple[dict, list[int]]:
    """({호출: {mode, limits, people}}, 확보 행의 좌석들)."""
    calls: dict[str, dict] = {}
    for row in await repo.rows(conn, PEOPLE, proposal_id):
        limits = None if row["headcount"] is None else {"headcount": row["headcount"], "taxi_type": row["taxi_type"]}
        call = calls.setdefault(row["call_id"], {"mode": row["mode"], "limits": limits, "people": []})
        call["people"].append({k: row[k] for k in ("participant_id", "role", "status", "dropoff", "dropoff_address")})
    return calls, [r["seat_count"] for r in await repo.rows(conn, HELD, proposal_id)]


def is_whole(calls: Mapping, stops, seats, held: list) -> bool:
    """stops는 경로의 하차 순서대로 [[참여자]]다. 제안 좌석과 확보 좌석이 같아야 한다."""
    try:
        riders = [i for alight in stops for i in alight]
        if type(seats) is not int or seats < 1 or held != [seats] or not all(stops) or len(riders) != len(set(riders)):
            return False
        people = [x["participant_id"] for c in calls.values() for x in c["people"]]
        if len(calls) == 1 and next(iter(calls.values()))["mode"] == "SOLO":
            return rules.check_group(calls, seats) is None and len(stops) == 1 and riders == people
        # 일행·동승은 좌석마다 한 사람이 정확히 한 번 내려야 한다
        return all(c["mode"] != "SOLO" for c in calls.values()) and len(people) == seats and sorted(riders) == sorted(people)
    except (AttributeError, KeyError, TypeError):
        return False
