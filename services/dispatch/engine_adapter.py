from psycopg import AsyncConnection

from dispatch import repository as repo

PICKUP = ("pickup_point_id", "lat", "lng")
CANDIDATE = ("driver_id", "vehicle_id", "lat", "lng", "recorded_at", "heading_degrees")


def proposer(selected_type, propose):
    async def send(conn, job_id, candidate_id, quote_request_id, quote_id, supply):
        return await propose(conn, selected_type(job_id=job_id, candidate_id=candidate_id, quote_request_id=quote_request_id,
                                                 quote_id=quote_id, supply=supply))
    return send


def eta_source(estimate, cost_version):
    """#106 supply.source에 넣을 값. 비용 버전을 모르면 None이라 연결을 보류한다.

    cost_version이 함수(async () -> str | None)면 supply.load가 조회할 때마다 지금 값을 읽는다.
    """
    if not (estimate and (callable(cost_version) or isinstance(cost_version, str) and cost_version.strip())):
        return None

    async def ask(pickup, candidates, depart_at):
        return await estimate({k: pickup[k] for k in PICKUP},
                              [{k: c[k] for k in CANDIDATE if k in c} for c in candidates], depart_at)
    return ask, cost_version


def consume_port(connect, consume_next):
    async def consume(proposal_id, supply):
        async with connect() as conn:
            return await consume_next(conn, proposal_id, supply=supply)
    return consume


def open_port(connect, open_attempt):
    async def send(proposal_id, version, last_no, supply):
        async with connect() as conn:
            return await open_attempt(conn, proposal_id, version, last_no, supply)
    return send


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


def request_viewer(request_view):
    async def view(conn, proposal_id, attempt_no):
        loaded = await load_request(conn, proposal_id, attempt_no)
        return loaded and request_view(*loaded)
    return view


async def load_request(conn: AsyncConnection, proposal_id: str, attempt_no: int) -> tuple[dict, dict] | None:
    """#106 request_view가 읽는 것만 잠금 없이 읽는다. 하나라도 없으면 None."""
    found = await repo.row(
        conn, "select p.version, p.pickup_at, p.entrance, x.snapshot, q.attempt_no, q.expires_at, r.seat_count as held_seats, z.zone_id, z.name, b.bay_id, b.bay_no,"
        " st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng"
        " from proposals p join dispatch_context x using (proposal_id) join driver_requests q using (proposal_id)"
        " join reservations r using (proposal_id) join bays b on b.bay_id = r.bay_id join zones z on z.zone_id = b.zone_id"
        " where p.proposal_id = %s and q.attempt_no = %s", proposal_id, attempt_no)
    if not found:
        return None
    people = await repo.rows(
        conn, "select c.call_id, c.mode, k.headcount, c.via::text as via, c.via_address, m.participant_id, m.dropoff_address"
        " from offer_parties o join calls c using (call_id) left join call_conditions k on k.call_id = c.call_id"
        " join party_members m on m.party_id = c.party_id and m.invite_status = 'ACCEPTED' where o.proposal_id = %s", proposal_id)
    calls = {}
    for person in people:
        calls.setdefault(person["call_id"], {"via": person["via"], "via_address": person["via_address"], "people": []})["people"].append(
            {k: person[k] for k in ("participant_id", "dropoff_address")})
    try:
        snapshot = found["snapshot"]
        plan, seats, income = snapshot["route_plan"], snapshot["seat_count"], snapshot["quote"]["estimated_income_krw"]
        stops = [s["alight"] for s in plan["stops"]]
        riders = [i for alight in stops for i in alight]
        is_whole = bool(riders) and all(stops) and len(riders) == len(set(riders)) and set(riders) <= {p["participant_id"] for p in people}
        # 단독 호출은 대표 한 명만 저장하므로 하차하는 사람 수 대신 신청한 인원과 비교한다
        is_solo = [p["mode"] for p in people] == ["SOLO"]
        is_whole = is_whole and seats == found["held_seats"] == (people[0]["headcount"] if is_solo else len(riders))
    except (KeyError, TypeError):
        return None
    if not (is_whole and _is_count(seats) and seats and _is_count(income)):
        return None
    p = {"proposal_id": proposal_id, "version": found["version"], "pickup_at": found["pickup_at"], "entrance": found["entrance"],
         "place": {**{k: found[k] for k in ("zone_id", "name", "lat", "lng")}, "bay": {"bay_id": found["bay_id"], "bay_no": found["bay_no"]}},
         "snapshot": {"seat_count": seats, "quote": {"estimated_income_krw": income}}, "calls": calls, "route_plan": plan}
    return p, {"attempt_no": found["attempt_no"], "expires_at": found["expires_at"]}
