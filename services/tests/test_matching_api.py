"""실제 Postgres와 HTTP로 확인한다. 아직 없는 모듈(길찾기 결과, 요금, B의 호출 고르기와 칸 점유와 기사 요청)만 여기서 대신한다."""
import asyncio
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import psycopg
import pytest

from test_boarding import add, events, key, make_shift, person

spots, bays = count(1), count(1)


def connect(api):
    return psycopg.AsyncConnection.connect(api.conn.info.dsn, password=api.conn.info.password)


def run(api, work):
    async def go():
        async with await connect(api) as conn:
            return await work(conn)
    return asyncio.run(go())


SUPPLY = {"route_cost_version": "MAP-2", "etas": {}}  # 매칭은 열어 보지 않고 B에 그대로 넘긴다


class FakeDispatch:
    """B(배차)를 대신한다. 호출과 칸의 점유는 B와 같은 열에, 기사 요청 회차는 시험용 표에 저장한다. 풀 때는 B의 SQL을 그대로 쓴다."""
    seconds = 90  # 점유나 정차가 끝날 때까지
    is_broken = False  # 점유를 풀다가 오류
    before_commit = None  # 기사 요청을 저장한 직후에 할 일
    while_locked = None  # 점유를 잡거나 확인한 직후, 매칭이 호출과 구성원을 잠근 동안에 할 일
    spoil = None  # 확보 결과를 바꿔 돌려준다
    is_owner_set = True  # 호출을 제안의 것으로 바꿀지

    def __init__(self):
        self.kept, self.jobs, self.held, self.supplies = set(), [], [], []

    async def waiting_groups(self, conn, *, job_id=None):
        """kept에 든 호출은 묶어 둔 짝이라 새 후보(open)로 주지 않는다."""
        self.jobs.append(job_id)
        cur = await conn.execute("select call_id from calls where status = 'REQUESTED' and mode = 'EXTERNAL_POOL'"
                                 " and (%s::text is null or dispatch_job_id = %s::text)", (job_id, job_id))
        ids = [call_id for call_id, in await cur.fetchall()]
        return SimpleNamespace(open=[i for i in ids if i not in self.kept], kept=[tuple(sorted(self.kept))] if self.kept else [])

    async def hold(self, conn, proposal_id, candidate, pickup_at, *, selected):
        from matching.proposals import Hold
        ids = [p.call_id for p in candidate.parties]
        cur = await conn.execute("select call_id, rep_id, detour, wait from offer_parties where proposal_id = %s", (proposal_id,))
        self.held.append(SimpleNamespace(candidate=candidate, pickup_at=pickup_at, selected=selected, offers=await cur.fetchall()))
        cur = await conn.execute("insert into bays (zone_id, bay_no, status) values ((select zone_id from dispatch_pickup_policy where pickup_point_id = %s), %s, 'OPEN')"
                                 " returning bay_id, clock_timestamp()", (candidate.pickup_point_id, str(next(bays))))
        bay, held_at = await cur.fetchone()
        cur = await conn.execute("select min(coalesce(c.wait_limit_at, c.requested_at + make_interval(mins => k.wait_limit))) from calls c"
                                 " join call_conditions k using (call_id) where call_id = any(%s)", (ids,))
        until = min(held_at + timedelta(seconds=self.seconds), pickup_at, (await cur.fetchone())[0])
        hold = Hold(held_at, min(held_at + timedelta(seconds=45), until), until)
        await conn.execute("insert into reservations (bay_id, proposal_id, start_at, end_at, seat_count, status, expires_at) values (%s, %s, %s, %s, %s, 'HELD', %s)",
                           (bay, proposal_id, pickup_at, pickup_at + minutes(5), candidate.headcount, until))
        if self.is_owner_set:
            await conn.execute("update calls set status = 'PROVISIONAL', active_proposal_id = %s, dispatch_job_id = null, dispatch_generation = dispatch_generation + 1"
                               " where call_id = any(%s) and dispatch_job_id = %s", (proposal_id, ids, selected.job_id))
        if self.while_locked:
            await self.while_locked()
        return self.spoil(hold) if self.spoil else hold

    async def is_held(self, conn, proposal_id):
        cur = await conn.execute("select 1 from reservations where proposal_id = %s and status = 'HELD' and expires_at > clock_timestamp() for update", (proposal_id,))
        if self.while_locked:
            await self.while_locked()
        return await cur.fetchone() is not None

    async def release(self, conn, proposal_id, reason):
        from dispatch import repository as repo
        p = await repo.load_offers(conn, proposal_id)
        p["calls"] = await repo.load_calls(conn, list(p["offers"]))
        await repo.release(conn, p, reason, await repo.clock(conn))
        if self.is_broken:
            raise RuntimeError("release")

    async def request_driver(self, conn, proposal_id, version, *, supply):
        self.supplies.append(supply)
        await conn.execute("insert into test_driver_rounds (proposal_id, version, round) values (%s, %s, 1)", (proposal_id, version))
        if self.before_commit:
            await self.before_commit()


@pytest.fixture(autouse=True)
def dispatch(api, monkeypatch):
    from dispatch import search
    from matching import proposals
    api.sql("drop table if exists test_driver_rounds")
    api.sql("create table test_driver_rounds (proposal_id text, version int, round int, primary key (proposal_id, round))")
    fake = FakeDispatch()
    monkeypatch.setattr(search, "waiting_groups", fake.waiting_groups, raising=False)  # B가 아직 만들지 않았다
    proposals.connect_dispatch(fake)
    yield fake
    proposals.connect_dispatch(None)
    api.sql("drop table test_driver_rounds")


def minutes(value):
    return timedelta(minutes=value)


def make_zone(api, lat, is_mapped=True):
    """승차 구역 ID와 B가 그 구역에 붙인 승차 지점 ID. is_mapped가 False면 지점을 정하지 않는다."""
    venue = add(api, "event_venues", name="시험장")
    zone = add(api, "zones", event_venue_id=venue, name="A구역", location=f"SRID=4326;POINT(127 {lat})", status="OPEN", sign_text="안내판")
    if is_mapped:
        add(api, "dispatch_pickup_policy", zone_id=zone, pickup_point_id=f"POINT-{zone}", stop_seconds=60, cutoff_lead_seconds=0, revision=1)
    return zone, f"POINT-{zone}"


@pytest.fixture
def spot(api):
    """테스트마다 5km 넘게 떨어진 승차 구역을 써서 다른 테스트의 구역과 섞이지 않게 한다."""
    lat = 33 + next(spots) * 0.05
    zone, point = make_zone(api, lat)
    return SimpleNamespace(lat=lat, zone=zone, point=point)


def pool_call(api, spot, size=1, gender="FEMALE", east=0.05, waited=0, ready=0, consent=True, **conditions):
    now = datetime.now(timezone.utc)
    origin = f"SRID=4326;POINT(127 {spot.lat})"
    policy = add(api, "fare_policies", policy_name=uuid.uuid4().hex, version=1, region="서울", valid_from=now, eligibility="{}", fare_rule="{}")
    party = add(api, "parties", party_status="ACTIVE", mode="EXTERNAL_POOL")
    people = [person(api, "customer") for _ in range(size)]
    for i, p in enumerate(people):
        api.sql("update members set gender = %s where member_id = %s", gender, p.id)
        invited = {} if i == 0 else {"invite_channel": "LINK", "invite_expires_at": now + timedelta(days=1)}
        p.participant = add(api, "party_members", party_id=party, member_id=p.id, role="MEMBER" if i else "REPRESENTATIVE", invite_status="ACCEPTED",
                            invite_seq=i + 1, dropoff=f"SRID=4326;POINT({127 + east} {spot.lat})", pool_consent_at=now if consent else None, **invited)
    call = add(api, "calls", party_id=party, policy_id=policy, origin=origin, origin_name="시험장", mode="EXTERNAL_POOL", payment_type="CARD",
               request_key=uuid.uuid4().hex, requested_at=now - minutes(waited))
    add(api, "call_conditions", **{"call_id": call, "ready_at": now + minutes(ready), "headcount": size, "taxi_type": "MEDIUM", "gender_rule": "SAME_GENDER",
                                   "max_size": 3, "walk_limit": 5, "wait_limit": 30, "detour_limit": 10, **conditions})
    return SimpleNamespace(id=call, people=people, rep=people[0])


async def candidates(conn, ids):
    from matching import repository
    from matching.engine import MatchInput, Travel, match, needed_legs
    requests, points = await repository.load_requests(conn, ids)
    excluded, now = await repository.excluded_pairs(conn, ids), await repository.db_now(conn)

    def seconds(start, to):
        return round(sum(abs(a - b) for a, b in zip(points[start], points[to])) * 20000)
    travel = [Travel(from_=a, to=b, seconds=seconds(a, b), meters=seconds(a, b) * 10) for a, b in needed_legs(requests, excluded, now)]
    return match(MatchInput(contract_version="0.1", now=now, requests=requests, travel=travel, excluded_pairs=excluded)).candidates


def find(api, *calls):
    return run(api, lambda conn: candidates(conn, [c.id for c in calls]))


def register(api, found):
    """상대를 찾는 두 호출을 새 매칭 작업의 것으로 바꾸고, B가 그 작업에서 이 후보를 골랐다고 본다."""
    job = f"job_{uuid.uuid4().hex}"
    add(api, "dispatch_jobs", job_id=job, request_body="{}")
    api.sql("update calls set dispatch_job_id = %s, dispatch_generation = dispatch_generation + 1 where call_id = any(%s) and status = 'REQUESTED'",
            job, [p.call_id for p in found.parties])
    return SimpleNamespace(job_id=job, candidate_id=found.candidate_id)


def save(api, found, later=120, selected=None, **changes):
    """승차는 later초 뒤다. changes는 둘째 일행의 견적에만 넣는다."""
    from matching import proposals
    selected = selected or register(api, found)

    async def work(conn):
        good = {"solo_est": 15000, "pooled_est": 9000, "cap": 10000, "route_plan_id": found.route_plan_id,
                "route_plan_version": found.route_plan_version, "expires_at": datetime.now(timezone.utc) + minutes(5)}
        first, second = found.parties
        quotes = {first.call_id: proposals.Quote(**good), second.call_id: proposals.Quote(**{**good, **changes})}
        return await proposals.create(conn, found, quotes, "동문", found.window.start_at + timedelta(seconds=later), selected=selected)
    return run(api, work)


@pytest.fixture
def pair(api, spot, dispatch):
    def go(size=1, hold=90, **kw):
        a, b = pool_call(api, spot, size, **kw), pool_call(api, spot, east=0.06)
        found, = find(api, a, b)
        dispatch.seconds = hold
        return SimpleNamespace(a=a, b=b, id=save(api, found), found=found)
    return go


def reply(api, x, who, decision="ACCEPTED", status=200, error=None, version=1, headers=None):
    return api("POST", f"/customer/dispatch-proposals/{x.id}/responses", who.token, status, error,
               json={"version": version, "decision": decision}, headers=headers or key())


def expire(api, x):
    api.sql("update proposals set expires_at = now() - interval '1 second' where proposal_id = %s", x.id)


def cancel(api, call):
    """취소하는 쪽은 호출의 상태와 소유자를 함께 바꾼다."""
    api.sql("update calls set status = 'CANCELED', active_proposal_id = null where call_id = %s", call.id)


def owners(api, *calls):
    return [api.sql("select status, active_proposal_id from calls where call_id = %s", c.id)[0] for c in calls]


def kinds(api, x):
    return [kind for kind, in api.sql("select kind from dispatch_events where proposal_id = %s order by created_at, dispatch_event_id", x.id)]


def state(api, x):
    return api.sql("select status, close_reason from proposals where proposal_id = %s", x.id)[0]


def details(api, x):
    """제안을 닫을 때 남긴 상세 사유. 닫지 않았으면 비어 있다."""
    return [reason for reason, in api.sql("select reason from dispatch_events where proposal_id = %s and kind = 'HOLD_RELEASE_REQUESTED'", x.id)]


def numbers(api, *calls):
    """호출마다 (후보를 다시 확인할 version, 앱이 순서를 가릴 state_version)."""
    return [api.sql("select version, state_version from calls where call_id = %s", c.id)[0] for c in calls]


def start_at(api, call, version, state_version):
    api.sql("update calls set version = %s, state_version = %s where call_id = %s", version, state_version, call.id)


def holds(api, x):
    return api.sql("select count(*) from reservations where proposal_id = %s and status = 'HELD'", x.id)[0][0]


def close(api, x):
    from matching import proposals
    return run(api, lambda conn: proposals.close_expired(conn, proposal_id=x.id))


def consume(api, x):
    from matching import proposals
    return run(api, lambda conn: proposals.consume_next(conn, x.id, supply=SUPPLY))


def queue(api, *steps, meanwhile=None):
    """배차 공통 잠금을 다른 연결이 쥔 동안 단계를 차례로 줄 세우고, 모두 기다리면 meanwhile을 하고 놓는다. 먼저 준 단계가 먼저 처리된다."""
    waiting = ("select count(*) from pg_locks where locktype = 'advisory' and not granted"
               " and database = (select oid from pg_database where datname = current_database())")
    with ThreadPoolExecutor(len(steps)) as pool:
        with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as holder:
            holder.execute("select pg_advisory_xact_lock(2, 1)")
            asked = []
            for step in steps:
                asked.append(pool.submit(step))
                until = time.monotonic() + 10
                while api.sql(waiting)[0][0] < len(asked):
                    assert time.monotonic() < until, "잠금을 기다리지 않음"
                    time.sleep(0.01)
            if meanwhile:
                meanwhile(SimpleNamespace(sql=lambda query, *values: holder.execute(query, values)))
        return [a.result(timeout=20) for a in asked]


def rounds(api, x):
    return api.sql("select version, round from test_driver_rounds where proposal_id = %s", x.id)


def change_representative(api, call):
    old, new = call.people
    api.sql("update party_members set role = 'MEMBER', invite_channel = 'LINK', invite_expires_at = now() + interval '1 day' where participant_id = %s", old.participant)
    api.sql("update party_members set role = 'REPRESENTATIVE', invite_channel = null, invite_expires_at = null where participant_id = %s", new.participant)


def seconds_left(api, x):
    return api.sql("select extract(epoch from expires_at - now())::float8 from proposals where proposal_id = %s", x.id)[0][0]


def test_reads_waiting_calls_in_engine_units(api, spot):
    from matching import repository
    a, b, c = pool_call(api, spot, 2, waited=3), pool_call(api, spot, consent=False), pool_call(api, spot, taxi_type="LARGE")
    api.sql("update call_conditions set gender_rule = 'ANY' where call_id = %s", b.id)
    requests, points = run(api, lambda conn: repository.load_requests(conn, [a.id, b.id, c.id]))
    assert [q.call_id for q in requests] == [a.id, b.id]
    first, second = requests
    assert (first.gender_rule, first.walk_limit_seconds, first.wait_limit_seconds, first.detour_limit_seconds) == ("SAME", 300, 1800, 600)
    assert (first.headcount, first.gender, first.pool_consent, first.representative_id) == (2, "FEMALE", True, a.rep.participant)
    assert (first.eligible, first.member_ids) == (True, tuple(p.id for p in a.people))
    assert first.wait_limit_at - first.requested_at == minutes(30)
    assert [(p.pickup_point_id, p.walk_seconds) for p in first.pickups] == [(spot.point, 0)]
    assert len(first.dropoffs) == 2 and set(first.dropoffs) | {spot.point} <= points.keys() and spot.zone not in points
    assert (second.gender_rule, second.pool_consent) == ("ANY", False)
    api.sql("update zones set status = 'CLOSED' where zone_id = %s", spot.zone)
    assert run(api, lambda conn: repository.load_requests(conn, [a.id]))[0][0].pickups == ()


def test_both_accept_and_hand_over_once(api, pair):
    x = pair(size=2)
    seen = api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)
    assert (seen["status"], seen["version"], seen["call_id"], seen["companion_count"]) == ("REP_PENDING", 1, x.a.id, 1)
    assert (seen["is_representative"], seen["is_response_required"], seen["decision"]) == (True, True, None)
    assert (seen["solo_fare_est"], seen["pooled_fare_est"], seen["fare_cap"]) == (15000, 9000, 10000)
    assert seen["wait_seconds"] is None
    assert [s["is_mine"] for s in seen["stops"]] == [True, False] and x.b.id not in str(seen)
    member = api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.people[1].token)
    assert (member["is_representative"], member["is_response_required"]) == (False, False)
    matching = api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)
    assert (matching["matching_status"], matching["proposal"]["proposal_id"]) == ("PROPOSED", x.id)
    assert 40 < seconds_left(api, x) <= 45

    first = reply(api, x, x.a.rep)
    assert (first["decision"], first["status"], first["is_all_accepted"]) == ("ACCEPTED", "REP_PENDING", False)
    assert api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)["dispatch_status"] == "WAITING_REPRESENTATIVES"
    second = reply(api, x, x.b.rep)
    assert (second["status"], second["is_all_accepted"]) == ("DRIVER_PENDING", True)
    assert 45 < seconds_left(api, x) <= 90
    assert kinds(api, x) == ["PROPOSED", "PROPOSED", "REP_ACCEPTED", "REP_ACCEPTED", "ALL_ACCEPTED", "DRIVER_SEARCH_REQUESTED"]
    dispatch = api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)
    assert (dispatch["dispatch_status"], dispatch["trip"]) == ("WAITING_DRIVER", None)
    assert api("GET", f"/customer/calls/{x.b.id}/matching", x.b.rep.token)["matching_status"] == "DISPATCHING"
    sent = events(api, x.b.id)
    assert [(e[0], e[3]["status"]) for e in sent] == [("group.proposed", "REP_PENDING"), ("proposal.updated", "REP_PENDING"),
                                                     ("group.confirmed", "DRIVER_PENDING")]
    assert [e[2] for e in sent] == [1, 2, 3] and numbers(api, x.a, x.b) == [(1, 3), (1, 3)]
    assert owners(api, x.a, x.b) == [("PROVISIONAL", x.id)] * 2 and rounds(api, x) == []  # 기사는 consume_next가 찾는다
    # 새 키로 같은 결정을 다시 보내면 처음 결과를, 다른 결정이면 오류를 준다. 그사이 제안이 넘어갔어도 처음 것 그대로다
    assert reply(api, x, x.b.rep) == second and reply(api, x, x.a.rep) == first
    reply(api, x, x.b.rep, "DECLINED", 409, "PROPOSAL_ALREADY_RESPONDED")
    assert len(kinds(api, x)) == 6 and len(events(api, x.b.id)) == 3


def test_replies_at_the_same_time(api, pair):
    for _ in range(3):
        x = pair()
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda who, x=x: reply(api, x, who), (x.a.rep, x.b.rep)))
        assert sorted(r["is_all_accepted"] for r in replies) == [False, True]
        assert kinds(api, x).count("ALL_ACCEPTED") == kinds(api, x).count("DRIVER_SEARCH_REQUESTED") == 1


def test_same_key_gives_the_first_result(api, pair):
    x, headers = pair(), key()
    first = reply(api, x, x.a.rep, headers=headers)
    assert reply(api, x, x.a.rep, headers=headers) == first
    reply(api, x, x.a.rep, "DECLINED", 409, "IDEMPOTENCY_KEY_REUSED", headers=headers)
    assert kinds(api, x).count("REP_ACCEPTED") == 1
    expire(api, x)
    assert reply(api, x, x.a.rep, headers=headers) == first
    api("POST", f"/customer/dispatch-proposals/{x.id}/responses", x.b.rep.token, 400, "INVALID_REQUEST", json={"version": 1, "decision": "ACCEPTED"})


def test_who_can_see_and_reply(api, pair):
    x, other = pair(size=2), person(api, "customer")
    reply(api, x, x.a.people[1], status=403, error="NOT_REPRESENTATIVE")
    reply(api, x, other, status=404, error="PROPOSAL_NOT_FOUND")
    reply(api, SimpleNamespace(id="prop_none"), x.a.rep, status=404, error="PROPOSAL_NOT_FOUND")
    reply(api, x, SimpleNamespace(token=None), status=401, error="UNAUTHORIZED")
    reply(api, x, x.a.rep, status=409, error="VERSION_CONFLICT", version=2)
    reply(api, x, x.a.rep, "MAYBE", 400, "INVALID_REQUEST")
    api("GET", f"/customer/dispatch-proposals/{x.id}", other.token, 404, "PROPOSAL_NOT_FOUND")
    for path in ("matching", "dispatch"):
        api("GET", f"/customer/calls/{x.a.id}/{path}", other.token, 403, "NOT_CALL_MEMBER")
        api("GET", f"/customer/calls/call_none/{path}", other.token, 404, "CALL_NOT_FOUND")
        api("GET", f"/customer/calls/{x.a.id}/{path}", None, 401, "UNAUTHORIZED")
    assert kinds(api, x) == ["PROPOSED", "PROPOSED"]


@pytest.mark.parametrize("decision, other", [("ACCEPTED", "DECLINED"), ("DECLINED", "ACCEPTED")])
@pytest.mark.parametrize("is_member_first", [True, False])
def test_reply_is_saved_only_for_the_party_i_represent(api, pair, monkeypatch, is_member_first, decision, other):
    """A의 일반 구성원이자 B의 대표인 사람. 두 줄을 어떤 순서로 읽어도 B의 줄만 쓴다."""
    from matching import repository
    x, read = pair(size=2), repository.read_offers
    both = x.b.rep
    api.sql("update party_members set member_id = %s where participant_id = %s", both.id, x.a.people[1].participant)

    async def in_order(*args):
        return sorted(await read(*args), key=lambda o: (o.call_id == x.a.id) != is_member_first)
    monkeypatch.setattr(repository, "read_offers", in_order)

    def view():
        seen = api("GET", f"/customer/dispatch-proposals/{x.id}", both.token)
        return seen["call_id"], seen["is_representative"], seen["is_response_required"], seen["decision"]
    assert view() == (x.b.id, True, True, None)
    first = reply(api, x, both, decision)
    assert (first["call_id"], first["decision"], first["is_all_accepted"]) == (x.b.id, decision, False)
    assert dict(api.sql("select call_id, decision from offer_parties where proposal_id = %s", x.id)) == {x.a.id: None, x.b.id: decision}
    before = traces(api, x)
    assert reply(api, x, both, decision) == first
    reply(api, x, both, other, 409, "PROPOSAL_ALREADY_RESPONDED")
    assert traces(api, x) == before and view() == (x.b.id, True, False, decision)
    if decision == "ACCEPTED":
        assert reply(api, x, x.a.rep)["is_all_accepted"] is True


def test_representing_both_parties_is_too_ambiguous_to_reply():
    from matching.proposals import _own_offer
    mine = [SimpleNamespace(call_id=name, is_member=True, is_representative=True) for name in "ab"]
    assert _own_offer(mine, is_writing=True) is None and _own_offer(mine) is mine[0]


def test_declined_pair_is_not_proposed_again(api, pair):
    x = pair()
    first = reply(api, x, x.a.rep)
    data = reply(api, x, x.b.rep, "DECLINED")
    assert (data["status"], data["close_reason"], data["is_all_accepted"]) == ("CLOSED", "REP_REJECTED", False)
    assert kinds(api, x)[-2:] == ["REP_DECLINED", "HOLD_RELEASE_REQUESTED"]
    seen = api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)
    assert (seen["matching_status"], seen["proposal"]["close_reason"]) == ("SEARCHING", "REP_REJECTED")
    assert reply(api, x, x.b.rep, "DECLINED") == data
    again = reply(api, x, x.a.rep)  # 그 뒤에 닫혔어도 처음 준 응답이다
    assert again == first and (again["decision"], again["status"], again["close_reason"]) == ("ACCEPTED", "REP_PENDING", None)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_ALREADY_RESPONDED")
    assert holds(api, x) == 0 and details(api, x) == ["REP_REJECTED"] and owners(api, x.a, x.b) == [("REQUESTED", None)] * 2
    assert [e[0] for e in events(api, x.a.id)] == ["group.proposed", "proposal.updated", "group.closed"]
    assert find(api, x.a, x.b) == ()


def test_late_reply_closes_the_proposal(api, pair):
    x = pair()
    reply(api, x, x.a.rep)
    expire(api, x)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_EXPIRED")
    assert state(api, x) == ("CLOSED", "REP_TIMEOUT") and holds(api, x) == 0
    assert kinds(api, x)[-1] == "HOLD_RELEASE_REQUESTED" and "DRIVER_SEARCH_REQUESTED" not in kinds(api, x)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_EXPIRED")
    assert details(api, x) == ["REP_TIMEOUT"]
    assert find(api, x.a, x.b) == ()


def test_reading_closes_an_expired_proposal(api, pair):
    x = pair()
    expire(api, x)
    assert api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)["status"] == "CLOSED"
    assert api("GET", f"/customer/calls/{x.b.id}/dispatch", x.b.rep.token)["dispatch_status"] == "SEARCHING"


def test_close_and_release_together(api, pair, dispatch):
    x = pair()
    expire(api, x)
    dispatch.is_broken = True
    with pytest.raises(RuntimeError):
        close(api, x)
    assert state(api, x) == ("REP_PENDING", None) and holds(api, x) == 1 and kinds(api, x) == ["PROPOSED", "PROPOSED"]
    dispatch.is_broken = False
    assert (close(api, x), close(api, x)) == (1, 0)
    assert state(api, x) == ("CLOSED", "REP_TIMEOUT") and holds(api, x) == 0
    assert kinds(api, x) == ["PROPOSED", "PROPOSED", "HOLD_RELEASE_REQUESTED"]


def test_earlier_deadline_wins(api, pair, spot, dispatch):
    x = pair(hold=20)
    assert 10 < seconds_left(api, x) <= 20
    reply(api, x, x.a.rep)
    reply(api, x, x.b.rep)
    assert 5 < seconds_left(api, x) <= 20
    dispatch.seconds = 90
    a, b = pool_call(api, spot), pool_call(api, spot)
    api.sql("update calls set wait_limit_at = now() + interval '30 seconds' where call_id = %s", a.id)
    found, = find(api, a, b)
    assert 20 < seconds_left(api, SimpleNamespace(id=save(api, found, later=25))) <= 30


def test_only_the_representatives_fault_excludes_the_pair(api, pair, dispatch):
    x = pair(hold=20)  # 45초보다 점유가 먼저 끝난다
    expire(api, x)
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["DEADLINE_PASSED"]
    assert api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)["close_reason"] == "RECHECK_FAILED"
    assert events(api, x.a.id)[-1][3]["close_reason"] == "RECHECK_FAILED"
    reply(api, x, x.a.rep, status=409, error="PROPOSAL_EXPIRED")  # 저장값이 같아도 상세 사유로 만료를 가린다
    found, = find(api, x.a, x.b)
    dispatch.seconds = 90
    y = SimpleNamespace(id=save(api, found))
    api.sql("delete from reservations where proposal_id = %s", y.id)
    reply(api, y, x.a.rep, status=409, error="PROPOSAL_CLOSED")
    assert state(api, y) == ("CLOSED", "RECHECK_FAILED") and details(api, y) == ["HOLD_LOST"]
    assert len(find(api, x.a, x.b)) == 1


def test_changed_call_is_not_proposed(api, spot):
    from matching.proposals import StaleCandidate
    a, b = pool_call(api, spot), pool_call(api, spot)
    found, = find(api, a, b)
    api.sql("update calls set version = version + 1 where call_id = %s", a.id)
    with pytest.raises(StaleCandidate):
        save(api, found)
    found, = find(api, a, b)
    save(api, found)
    with pytest.raises(StaleCandidate):
        save(api, found)
    assert find(api, a, b) == ()
    assert api.sql("select count(*) from offer_parties where call_id = %s", a.id) == [(1,)]


@pytest.mark.parametrize("change", [
    {"expires_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}, {"route_plan_id": "route_other"}, {"route_plan_version": 2}, {"pooled_est": 15000}])
def test_quote_must_be_valid_and_cheaper(api, spot, change):
    from matching.proposals import StaleCandidate
    a, b = pool_call(api, spot), pool_call(api, spot)
    found, = find(api, a, b)
    with pytest.raises(StaleCandidate):
        save(api, found, **change)
    assert api.sql("select count(*) from offer_parties where call_id = %s", a.id) == [(0,)]
    assert api.sql("select count(*) from reservations r join bays b using (bay_id) where b.zone_id = %s", spot.zone) == [(0,)]
    save(api, found)


def test_closed_point_is_not_proposed(api, spot):
    from matching.proposals import StaleCandidate
    a, b = pool_call(api, spot), pool_call(api, spot)
    found, = find(api, a, b)
    api.sql("update zones set status = 'CLOSED' where zone_id = %s", spot.zone)
    with pytest.raises(StaleCandidate):
        save(api, found)


def saved(api, spot, *calls):
    """제안을 만들다 실패하면 하나도 늘지 않아야 하는 것."""
    return (api.sql("select count(*) from proposals"), api.sql("select count(*) from offer_parties where call_id = any(%s)", [c.id for c in calls]),
            api.sql("select count(*) from reservations r join bays b using (bay_id) where b.zone_id = %s", spot.zone),
            numbers(api, *calls))


def move_away(api, spot, call):
    """출발지를 승차 구역에서 약 220m(도보 3분쯤) 떨어뜨린다."""
    api.sql("update calls set origin = %s where call_id = %s", f"SRID=4326;POINT(127 {spot.lat + 0.002})", call.id)


@pytest.mark.parametrize("far", [0, 1])
def test_pickup_must_be_reachable_after_the_hold(api, spot, dispatch, far):
    from matching.proposals import StaleCandidate
    calls = pool_call(api, spot), pool_call(api, spot, east=0.06)
    move_away(api, spot, calls[far])
    found, = find(api, *calls)
    assert sorted(p.walk_seconds > 150 for p in found.parties) == [False, True]
    before = saved(api, spot, *calls)
    dispatch.while_locked = lambda: asyncio.sleep(1.5)  # 칸을 잡는 사이 가장 이른 승차 시각에는 늦는다
    with pytest.raises(StaleCandidate, match="닿지 못한다"):
        save(api, found, later=0)
    assert saved(api, spot, *calls) == before
    dispatch.while_locked = None
    save(api, found, later=60)


def test_pickup_uses_the_walk_of_now(api, spot):
    from matching.proposals import StaleCandidate
    a, b = pool_call(api, spot), pool_call(api, spot, east=0.06)
    found, = find(api, a, b)
    assert [p.walk_seconds for p in found.parties] == [0, 0]
    move_away(api, spot, b)
    before = saved(api, spot, a, b)
    with pytest.raises(StaleCandidate, match="닿지 못한다"):
        save(api, found, later=100)
    assert saved(api, spot, a, b) == before
    save(api, found, later=300)


def test_not_ready_or_any_gender_is_not_matched(api, spot):
    a = pool_call(api, spot)
    assert find(api, a, pool_call(api, spot, ready=5)) == ()
    assert find(api, a, pool_call(api, spot, gender_rule="ANY")) == ()


def test_changed_representative_cannot_reply(api, pair):
    x = pair(size=2)
    reply(api, x, x.a.rep)
    change_representative(api, x.a)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_CLOSED")
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"] and holds(api, x) == 0
    for who in x.a.people:  # 옛 대표는 대표가 아니고, 새 대표는 제안을 받은 사람이 아니다
        reply(api, x, who, status=403, error="NOT_REPRESENTATIVE")
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x)


def test_new_proposal_waits_for_a_representative_change(api, spot):
    """대표를 바꾸는 트랜잭션이 먼저 시작했으면 끝나기를 기다렸다가 새 대표에게 제안한다."""
    a, b = pool_call(api, spot, 2), pool_call(api, spot, east=0.06)
    found, = find(api, a, b)
    with ThreadPoolExecutor(1) as pool, psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        change_representative(SimpleNamespace(sql=lambda query, *values: other.execute(query, values)), a)
        saving = pool.submit(save, api, found)
        with pytest.raises(TimeoutError):
            saving.result(timeout=1)
        other.commit()
        proposal = saving.result(timeout=10)
    assert api.sql("select rep_id from offer_parties where proposal_id = %s and call_id = %s", proposal, a.id) == [(a.people[1].participant,)]


def test_members_cannot_change_until_the_proposal_is_saved(api, spot, dispatch):
    """제안, 응답, 기사 요청이 자격을 확인한 뒤 커밋할 때까지 두 일행의 구성원은 바뀌지 않는다."""
    a, b = pool_call(api, spot, 2), pool_call(api, spot, east=0.06)
    found, = find(api, a, b)
    blocked = []

    async def change_members():
        async with await connect(api) as other:
            await other.set_autocommit(True)
            await other.execute("set lock_timeout = '50ms'")
            for p in (*a.people, *b.people):
                try:
                    await other.execute("update party_members set role = role where participant_id = %s", (p.participant,))
                    blocked.append(False)
                except psycopg.errors.LockNotAvailable:
                    blocked.append(True)
    dispatch.while_locked = change_members
    x = SimpleNamespace(id=save(api, found))
    for step in (lambda: reply(api, x, a.rep), lambda: reply(api, x, b.rep), lambda: consume(api, x)):
        assert blocked and all(blocked)
        blocked.clear()
        step()
    assert blocked and all(blocked)
    assert rounds(api, x) == [(1, 1)]


def test_consent_does_not_carry_over_to_a_new_version(api, pair):
    x = pair()
    reply(api, x, x.a.rep)
    api.sql("update proposals set version = 2 where proposal_id = %s", x.id)
    assert api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)["is_response_required"] is True
    assert reply(api, x, x.b.rep, version=2)["is_all_accepted"] is False
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x)
    reply(api, x, x.a.rep, status=409, error="VERSION_CONFLICT")
    assert reply(api, x, x.a.rep, version=2)["is_all_accepted"] is True
    assert consume(api, x) == x.id and rounds(api, x) == [(2, 1)]


def lose_offer(api, x):
    """b의 호출이 풀리고 응답할 줄도 사라졌다. a의 호출과 칸은 아직 이 제안이 쥐고 있다."""
    api.sql("update calls set status = 'REQUESTED', active_proposal_id = null where call_id = %s", x.b.id)
    api.sql("delete from offer_parties where proposal_id = %s and call_id = %s", x.id, x.b.id)


def test_one_offer_is_never_handed_over(api, pair):
    """칸을 잡은 동승 제안이 한 일행의 줄을 잃으면 넘기지 않고 닫아 남은 호출과 칸을 푼다."""
    x = pair()
    lose_offer(api, x)
    assert owners(api, x.a) == [("PROVISIONAL", x.id)] and holds(api, x) == 1
    reply(api, x, x.a.rep, status=409, error="PROPOSAL_CLOSED")
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x)
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"] and holds(api, x) == 0
    assert owners(api, x.a, x.b) == [("REQUESTED", None)] * 2 and exclusions(api, x) == 0
    assert consume(api, x) is None and rounds(api, x) == []


def test_canceled_call_blocks_the_hand_over(api, pair):
    x = pair()
    reply(api, x, x.a.rep)
    cancel(api, x.a)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_CLOSED")
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x)
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"]
    assert owners(api, x.a, x.b) == [("CANCELED", None), ("REQUESTED", None)] and holds(api, x) == 0
    assert api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)["dispatch_status"] == "ENDED"


def unfinished(api, x):
    return api.sql("select count(*) from dispatch_events where proposal_id = %s and kind = 'DRIVER_SEARCH_REQUESTED' and notified_at is null", x.id)[0][0]


def test_hand_over_survives_a_crash(api, pair, dispatch):
    x, rivals = pair(), []
    reply(api, x, x.a.rep)
    assert consume(api, x) is None and rounds(api, x) == []
    reply(api, x, x.b.rep)

    async def crash():
        raise RuntimeError
    dispatch.before_commit = crash
    with pytest.raises(RuntimeError):
        consume(api, x)
    assert rounds(api, x) == [] and unfinished(api, x) == 1 and holds(api, x) == 1
    assert owners(api, x.a, x.b) == [("PROVISIONAL", x.id)] * 2

    with ThreadPoolExecutor(1) as pool:
        async def crash_while_another_waits():  # 처리하는 동안 다른 소비자는 공통 잠금에서 기다린다
            dispatch.before_commit = None
            rivals.append(pool.submit(consume, api, x))
            with pytest.raises(TimeoutError):
                rivals[0].result(timeout=1)
            raise RuntimeError
        dispatch.before_commit = crash_while_another_waits
        with pytest.raises(RuntimeError):
            consume(api, x)
        assert rivals[0].result(timeout=10) == x.id  # 죽은 쪽이 쓴 것은 되돌아가고 기다리던 쪽이 이어받는다
    assert rounds(api, x) == [(1, 1)] and unfinished(api, x) == 0
    assert consume(api, x) is None and rounds(api, x) == [(1, 1)]


@pytest.mark.parametrize("change, expected, detail", [
    ("update calls set status = 'CANCELED', active_proposal_id = null where call_id = (select min(call_id) from offer_parties where proposal_id = %s)",
     ("CLOSED", "CALL_CANCELED"), ["CALL_CANCELED"]),
    ("update proposals set expires_at = now() - interval '1 second' where proposal_id = %s", ("CLOSED", "RECHECK_FAILED"), ["DEADLINE_PASSED"]),
    ("delete from reservations where proposal_id = %s", ("CLOSED", "RECHECK_FAILED"), ["HOLD_LOST"]),
    ("update offer_parties set decision = null, replied_at = null where proposal_id = %s", ("CLOSED", "RECHECK_FAILED"), ["OFFER_INVALID"]),
    ("update proposals set version = 2 where proposal_id = %s", ("DRIVER_PENDING", None), [])])  # 옛 version의 일은 버리고 제안은 그대로 둔다
def test_driver_is_not_requested_when_something_changed(api, pair, change, expected, detail):
    x = pair()
    reply(api, x, x.a.rep)
    reply(api, x, x.b.rep)
    api.sql(change, x.id)
    assert consume(api, x) is None
    assert rounds(api, x) == [] and unfinished(api, x) == 0 and state(api, x) == expected
    assert details(api, x) == detail and holds(api, x) == (0 if expected[0] == "CLOSED" else 1)


def test_driver_is_not_requested_after_the_representative_changed(api, pair):
    x = pair(size=2)
    reply(api, x, x.a.rep)
    reply(api, x, x.b.rep)
    change_representative(api, x.a)
    assert consume(api, x) is None and rounds(api, x) == []
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]


@pytest.fixture
def agreed(api, pair):
    """전원이 동의했지만 아직 B에 넘기지 않은 제안."""
    x = pair()
    reply(api, x, x.a.rep)
    reply(api, x, x.b.rep)
    return x


@pytest.mark.parametrize("path, before, ended", [("matching", "DISPATCHING", "WAIT_EXPIRED"), ("dispatch", "WAITING_DRIVER", "ENDED")])
def test_reading_closes_a_proposal_that_expired_before_the_hand_over(api, agreed, spot, path, before, ended):
    x = agreed

    def seen(call):
        return api("GET", f"/customer/calls/{call.id}/{path}", call.rep.token)[f"{path}_status"]
    api.sql("update calls set requested_at = requested_at - interval '40 minutes' where call_id = %s", x.a.id)
    assert seen(x.a) == before and unfinished(api, x) == 1  # 마감 전에는 그대로 둔다
    expire(api, x)
    assert (seen(x.a), seen(x.b)) == (ended, "SEARCHING")  # 대기가 끝난 호출은 끝나고, 남은 호출은 다시 찾는다
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["DEADLINE_PASSED"]
    assert holds(api, x) == unfinished(api, x) == 0
    assert consume(api, x) is None and rounds(api, x) == []
    assert len(find(api, x.b, pool_call(api, spot))) == 1


@pytest.mark.parametrize("is_handed_over", [True, False])
def test_expiry_leaves_other_driver_pending_proposals(api, agreed, is_handed_over):
    x = agreed
    if is_handed_over:
        assert consume(api, x) == x.id
    else:  # 남은 일이 옛 version의 것이다
        api.sql("update proposals set version = 2 where proposal_id = %s", x.id)
    expire(api, x)
    assert close(api, x) == 0
    assert api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)["matching_status"] == "DISPATCHING"
    assert api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)["dispatch_status"] == "WAITING_DRIVER"
    assert state(api, x) == ("DRIVER_PENDING", None) and holds(api, x) == 1 and details(api, x) == []
    assert unfinished(api, x) == (0 if is_handed_over else 1)


def test_expiry_and_hand_over_never_both_happen(api, agreed, dispatch):
    x, consumed = agreed, []
    expire(api, x)
    dispatch.is_broken = True
    with pytest.raises(RuntimeError):
        close(api, x)
    assert state(api, x) == ("DRIVER_PENDING", None) and holds(api, x) == unfinished(api, x) == 1  # 모두 되돌아간다
    dispatch.is_broken = False

    with ThreadPoolExecutor(1) as pool:
        async def consume_meanwhile():
            dispatch.while_locked = None
            consumed.append(pool.submit(consume, api, x))
            with pytest.raises(TimeoutError):
                consumed[0].result(timeout=1)
        dispatch.while_locked = consume_meanwhile
        assert close(api, x) == 1 and consumed[0].result(timeout=10) is None
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["DEADLINE_PASSED"]
    assert holds(api, x) == unfinished(api, x) == 0 and rounds(api, x) == []


def test_expiry_rechecks_after_waiting_for_the_hand_over(api, agreed, dispatch):
    """넘기는 도중에 마감이 지나면, 기다리던 만료 처리는 다시 확인하고 제안을 B에 맡긴다."""
    x, closing = agreed, []
    with ThreadPoolExecutor(1) as pool:
        async def close_meanwhile():
            await asyncio.sleep(2.1)
            closing.append(pool.submit(close, api, x))
            with pytest.raises(TimeoutError):
                closing[0].result(timeout=1)
        dispatch.before_commit = close_meanwhile
        api.sql("update proposals set expires_at = clock_timestamp() + interval '2 seconds' where proposal_id = %s", x.id)
        assert consume(api, x) == x.id
        assert closing[0].result(timeout=10) == 0
    assert state(api, x) == ("DRIVER_PENDING", None) and rounds(api, x) == [(1, 1)]
    assert holds(api, x) == 1 and unfinished(api, x) == 0


def expire_during(api, monkeypatch, x, name, is_before=False):
    """2초 뒤를 마감으로 정하고, 제안을 잠근 뒤에 부르는 repository 함수의 직후(is_before면 직전)에 마감이 지나게 한다."""
    from matching import repository
    real, waited = getattr(repository, name), []

    async def wait(conn):
        cur = await conn.execute("select expires_at > clock_timestamp() from proposals where proposal_id = %s", (x.id,))
        waited.append((await cur.fetchone())[0])
        await conn.execute("select pg_sleep_until(expires_at + interval '0.1 seconds') from proposals where proposal_id = %s", (x.id,))

    async def slow(conn, *args):
        if is_before:
            await wait(conn)
        result = await real(conn, *args)
        if not is_before:
            await wait(conn)
        return result
    monkeypatch.setattr(repository, name, slow)
    api.sql("update proposals set expires_at = clock_timestamp() + interval '2 seconds' where proposal_id = %s", x.id)
    return waited  # [True]면 한 번 불렸고 그때는 마감 전이었다


def test_driver_is_not_requested_when_the_deadline_passes_after_locking(api, agreed, dispatch, monkeypatch):
    x = agreed
    dispatch.is_broken = True
    with monkeypatch.context() as patch:
        waited = expire_during(api, patch, x, "lock_handoffs")
        with pytest.raises(RuntimeError):
            consume(api, x)
    assert waited == [True]
    assert state(api, x) == ("DRIVER_PENDING", None) and holds(api, x) == unfinished(api, x) == 1  # 모두 되돌아간다
    assert details(api, x) == rounds(api, x) == []

    dispatch.is_broken = False
    with monkeypatch.context() as patch:
        waited = expire_during(api, patch, x, "lock_handoffs")
        assert consume(api, x) is None
    assert waited == [True]
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["DEADLINE_PASSED"]
    assert holds(api, x) == unfinished(api, x) == 0 and rounds(api, x) == []


def test_old_hand_over_is_ignored_when_the_deadline_passes_after_locking(api, agreed, monkeypatch):
    x = agreed
    api.sql("update proposals set version = 2 where proposal_id = %s", x.id)
    waited = expire_during(api, monkeypatch, x, "lock_handoffs")
    assert consume(api, x) is None and waited == [True]
    assert state(api, x) == ("DRIVER_PENDING", None) and holds(api, x) == 1 and details(api, x) == []
    assert unfinished(api, x) == 0 and rounds(api, x) == []


@pytest.mark.parametrize("decision", ["ACCEPTED", "DECLINED"])
def test_reply_is_not_saved_when_the_deadline_passes_after_locking(api, pair, monkeypatch, decision):
    x = pair()
    reply(api, x, x.a.rep)
    with monkeypatch.context() as patch:
        waited = expire_during(api, patch, x, "save_decision", is_before=True)
        reply(api, x, x.b.rep, decision, 409, "PROPOSAL_EXPIRED")
    assert waited == [True]
    assert kinds(api, x) == ["PROPOSED", "PROPOSED", "REP_ACCEPTED"] and state(api, x) == ("REP_PENDING", None)
    assert api.sql("select decision from offer_parties where proposal_id = %s and call_id = %s", x.id, x.b.id) == [(None,)]
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "REP_TIMEOUT") and holds(api, x) == 0


def test_views_show_the_proposal_that_ended_last(api, pair, spot):
    """먼저 거절된 제안의 예정 마감이 더 늦어도, 나중에 끝난 제안을 보여 준다."""
    x = pair()

    def seen():
        found = [api("GET", f"/customer/calls/{x.a.id}/{path}", x.a.rep.token)["proposal"] for path in ("matching", "dispatch")]
        return [(p["proposal_id"], p["status"], p["close_reason"]) for p in found]
    reply(api, x, x.a.rep, "DECLINED")
    assert seen() == [(x.id, "CLOSED", "REP_REJECTED")] * 2
    other = pool_call(api, spot, east=0.06)
    found, = find(api, x.a, other)
    y = SimpleNamespace(id=save(api, found))
    api.sql("update proposals set expires_at = now() + interval '10 minutes' where proposal_id = %s", x.id)
    assert seen() == [(y.id, "REP_PENDING", None)] * 2  # 진행 중인 제안이 먼저다
    expire(api, y)
    assert seen() == [(y.id, "CLOSED", "REP_TIMEOUT")] * 2
    for ended in (y, x):  # 끝난 기록이 없으면 제안의 마지막 기록으로 가린다
        api.sql("delete from dispatch_events where proposal_id = %s and kind = 'HOLD_RELEASE_REQUESTED'", ended.id)
        assert seen() == [(y.id, "CLOSED", "REP_TIMEOUT")] * 2


def edit(api, call, version, status=200, error=None, who=None, headers=None, **changes):
    return api("PATCH", f"/customer/calls/{call.id}/preferences", (who or call.rep).token, status, error,
               json={"version": version, **changes}, headers=headers or key())


def test_preferences_keep_the_first_request_time(api, spot):
    call, headers = pool_call(api, spot, 2, waited=10), key()
    path = f"/customer/calls/{call.id}/matching"
    before = api("GET", path, call.people[1].token)
    assert (before["matching_status"], before["state_version"], before["is_representative"], before["proposal"]) == ("SEARCHING", 0, False, None)
    assert 600 <= before["elapsed_seconds"] < 630 and 1170 < before["remaining_seconds"] <= 1200
    changed = edit(api, call, 0, wait_limit_minutes=20, detour_limit_minutes=5, headers=headers)
    assert changed["preferences"] == {"taxi_type": "MEDIUM", "gender_rule": "SAME_GENDER", "max_size": 3, "walk_limit_minutes": 5,
                                      "wait_limit_minutes": 20, "detour_limit_minutes": 5}
    assert (changed["requested_at"], changed["state_version"]) == (before["requested_at"], 1)
    assert edit(api, call, 0, wait_limit_minutes=20, detour_limit_minutes=5, headers=headers) == changed
    after = api("GET", path, call.rep.token)
    assert after["preferences"] == changed["preferences"] and 570 < after["remaining_seconds"] <= 600
    assert api.sql("select wait_limit_at - requested_at from calls where call_id = %s", call.id) == [(minutes(20),)]
    edit(api, call, 1, 409, "WAIT_LIMIT_ELAPSED", wait_limit_minutes=10)
    edit(api, call, 0, 409, "VERSION_CONFLICT", walk_limit_minutes=3)
    edit(api, call, 1, 409, "MIXED_CONSENT_REQUIRED", gender_rule="ANY")
    edit(api, call, 1, 400, "INVALID_REQUEST", max_size=2)
    edit(api, call, 1, 400, "INVALID_REQUEST")
    edit(api, call, 1, 400, "INVALID_REQUEST", walk_limit_minutes=None)
    edit(api, call, 1, 403, "NOT_REPRESENTATIVE", who=call.people[1], walk_limit_minutes=3)
    edit(api, call, 1, 403, "NOT_CALL_MEMBER", who=person(api, "customer"), walk_limit_minutes=3)
    assert api("GET", path, call.rep.token)["state_version"] == 1 and numbers(api, call) == [(2, 1)]
    assert [(e[0], e[2]) for e in events(api, call.id)] == [("matching.updated", 1)]


def test_any_gender_is_refused_even_when_everyone_agreed(api, spot):
    call, other = pool_call(api, spot, 2), pool_call(api, spot)
    api.sql("update party_members set mixed_consent_at = now() where participant_id = any(%s)", [p.participant for p in call.people])
    edit(api, call, 0, 409, "GENDER_RULE_NOT_SUPPORTED", gender_rule="ANY", walk_limit_minutes=3)
    assert api.sql("select k.gender_rule, k.walk_limit, c.version, c.state_version from calls c join call_conditions k using (call_id) where call_id = %s",
                   call.id) == [("SAME_GENDER", 5, 1, 0)]
    assert events(api, call.id) == [] and len(find(api, call, other)) == 1
    # 전에 저장된 ANY는 후보가 되지 않고, 같은 성별로 되돌릴 수 있다
    api.sql("update call_conditions set gender_rule = 'ANY' where call_id = %s", call.id)
    assert find(api, call, other) == ()
    assert edit(api, call, 0, gender_rule="SAME_GENDER")["preferences"]["gender_rule"] == "SAME_GENDER"
    assert len(find(api, call, other)) == 1


def test_preferences_wait_for_the_proposal(api, pair):
    x = pair()
    edit(api, x.a, 1, 409, "PROPOSAL_IN_PROGRESS", walk_limit_minutes=3)
    reply(api, x, x.a.rep, "DECLINED")
    assert edit(api, x.a, 2, walk_limit_minutes=3)["state_version"] == 3
    api.sql("update calls set status = 'CANCELED' where call_id = %s", x.a.id)
    edit(api, x.a, 3, 409, "CALL_NOT_SEARCHING", walk_limit_minutes=4)


def test_wait_expired_and_not_a_pool_call(api, spot):
    late, solo = pool_call(api, spot, waited=40), pool_call(api, spot)
    seen = api("GET", f"/customer/calls/{late.id}/matching", late.rep.token)
    assert (seen["matching_status"], seen["remaining_seconds"]) == ("WAIT_EXPIRED", 0)
    assert api("GET", f"/customer/calls/{late.id}/dispatch", late.rep.token)["dispatch_status"] == "ENDED"
    edit(api, late, 0, 409, "WAIT_LIMIT_ELAPSED", wait_limit_minutes=60)  # 한도를 늘려도 되살아나지 않는다
    edit(api, late, 0, 409, "WAIT_LIMIT_ELAPSED", walk_limit_minutes=3)
    api.sql("update calls set mode = 'SOLO' where call_id = %s", solo.id)
    api("GET", f"/customer/calls/{solo.id}/matching", solo.rep.token, 409, "NOT_POOL_CALL")
    assert api("GET", f"/customer/calls/{solo.id}/dispatch", solo.rep.token)["dispatch_status"] == "SEARCHING"


def traces(api, x):
    """제안을 정리하면 달라지는 것."""
    return state(api, x), kinds(api, x), holds(api, x), events(api, x.a.id, x.b.id), numbers(api, x.a, x.b)


@pytest.mark.parametrize("is_connected", [True, False])
def test_only_the_permitted_close_an_ended_proposal(api, pair, is_connected):
    from matching import proposals
    x, other = pair(size=2), person(api, "customer")
    expire(api, x)
    before = traces(api, x)
    if not is_connected:
        proposals.connect_dispatch(None)
    api("GET", f"/customer/dispatch-proposals/{x.id}", other.token, 404, "PROPOSAL_NOT_FOUND")
    reply(api, x, other, status=404, error="PROPOSAL_NOT_FOUND")
    reply(api, SimpleNamespace(id="prop_none"), other, status=404, error="PROPOSAL_NOT_FOUND")
    for path in ("matching", "dispatch"):
        api("GET", f"/customer/calls/{x.a.id}/{path}", other.token, 403, "NOT_CALL_MEMBER")
    edit(api, x.a, 1, 403, "NOT_CALL_MEMBER", who=other, walk_limit_minutes=3)
    # 대표가 아닌 일행은 볼 수만 있다
    member = x.a.people[1]
    reply(api, x, member, status=403, error="NOT_REPRESENTATIVE")
    edit(api, x.a, 1, 403, "NOT_REPRESENTATIVE", who=member, walk_limit_minutes=3)
    assert traces(api, x) == before
    if is_connected:
        assert api("GET", f"/customer/calls/{x.a.id}/matching", member.token)["matching_status"] == "SEARCHING"
        assert state(api, x) == ("CLOSED", "REP_TIMEOUT") and holds(api, x) == 0
    else:
        api("GET", f"/customer/calls/{x.a.id}/matching", member.token, 503, "DISPATCH_UNAVAILABLE")
        assert traces(api, x) == before


@pytest.mark.parametrize("is_reply", [True, False])
def test_permission_is_checked_again_after_waiting_for_the_lock(api, pair, is_reply):
    """요청이 잠금을 기다리는 사이 대표가 바뀌면 옛 대표의 요청으로는 정리하지 않는다."""
    x = pair(size=2)
    expire(api, x)
    before = traces(api, x)

    def ask():
        if is_reply:
            reply(api, x, x.a.rep, status=403, error="NOT_REPRESENTATIVE")
        else:
            edit(api, x.a, 1, 403, "NOT_REPRESENTATIVE", walk_limit_minutes=3)
    with ThreadPoolExecutor(1) as pool, psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        change_representative(SimpleNamespace(sql=lambda query, *values: other.execute(query, values)), x.a)
        asking = pool.submit(ask)
        with pytest.raises(TimeoutError):
            asking.result(timeout=1)
        other.commit()
        asking.result(timeout=10)
    assert traces(api, x) == before


def test_same_key_gives_the_first_result_after_the_representative_changed(api, pair):
    x, headers = pair(size=2), key()
    first = reply(api, x, x.a.rep, headers=headers)
    change_representative(api, x.a)
    before = traces(api, x)
    assert reply(api, x, x.a.rep, headers=headers) == first
    assert traces(api, x) == before


def test_one_failed_hand_over_does_not_block_the_rest(api, pair, dispatch, monkeypatch):
    """어느 제안을 넘길지는 B가 정한다. 매칭은 지정한 건만 처리하고 다른 건은 건드리지 않는다."""
    bad, good = pair(), pair()
    for x in (bad, good):
        reply(api, x, x.a.rep)
        reply(api, x, x.b.rep)
    request, tried, broken = dispatch.request_driver, [], {bad.id}

    async def request_driver(conn, proposal_id, version, *, supply):
        tried.append(proposal_id)
        await request(conn, proposal_id, version, supply=supply)
        if proposal_id in broken:
            raise RuntimeError("request_driver")
    monkeypatch.setattr(dispatch, "request_driver", request_driver)
    before = traces(api, bad), traces(api, good)
    # 넘길 것이 없다고 하지 않고 오류를 낸다. 그 건은 처음 그대로 남는다
    with pytest.raises(RuntimeError):
        consume(api, bad)
    assert tried == [bad.id] and (traces(api, bad), traces(api, good)) == before
    assert consume(api, good) == good.id and tried == [bad.id, good.id]
    assert rounds(api, good) == [(1, 1)] and unfinished(api, good) == 0
    assert traces(api, bad) == before[0] and rounds(api, bad) == [] and unfinished(api, bad) == 1

    broken.clear()
    assert consume(api, bad) == bad.id and rounds(api, bad) == [(1, 1)] and unfinished(api, bad) == 0
    tried.clear()
    assert consume(api, bad) is None and consume(api, good) is None and tried == []
    assert all(supply is SUPPLY for supply in dispatch.supplies)


def test_both_views_agree_when_the_wait_ends(api, pair):
    x = pair()

    def seen():
        return tuple(api("GET", f"/customer/calls/{x.a.id}/{path}", x.a.rep.token)[f"{path}_status"] for path in ("matching", "dispatch"))
    api.sql("update calls set requested_at = requested_at - interval '40 minutes' where call_id = %s", x.a.id)
    assert seen() == ("PROPOSED", "WAITING_REPRESENTATIVES")  # 진행 중인 제안이 먼저다
    expire(api, x)
    assert seen() == ("WAIT_EXPIRED", "ENDED")
    assert state(api, x) == ("CLOSED", "REP_TIMEOUT")


def test_dispatch_shows_the_assigned_trip(api, pair):
    x, driver = pair(), make_shift(api)
    reply(api, x, x.a.rep)
    reply(api, x, x.b.rep)
    # 기사가 수락한 뒤 B가 저장할 줄
    api.sql("update proposals set status = 'CONFIRMED', shift_id = %s where proposal_id = %s", driver.shift, x.id)
    api.sql("update calls set status = 'CONFIRMED', active_proposal_id = null where call_id = any(%s)", [x.a.id, x.b.id])
    trip = add(api, "trips", shift_id=driver.shift, final_proposal_id=x.id, plate_shown=driver.plate)
    add(api, "trip_parties", trip_id=trip, accepted_proposal_id=x.id, call_id=x.a.id, pin_ref=uuid.uuid4().hex)
    seen = api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)
    assert (seen["dispatch_status"], seen["trip"]["trip_id"], seen["trip"]["driver"]) == ("ASSIGNED", trip, {"name": "김도현"})
    assert seen["trip"]["vehicle"] == {"plate_number": driver.plate, "model": "쏘나타", "color": "파란색", "taxi_type": "MEDIUM"}
    assert api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)["matching_status"] == "MATCHED"
    api.sql("update trips set status = 'COMPLETED' where trip_id = %s", trip)
    api.sql("update calls set status = 'COMPLETED' where call_id = %s", x.a.id)
    assert api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)["dispatch_status"] == "ENDED"


def shown(api, x, call):
    """세 조회가 알려 주는 상태 번호."""
    paths = f"/customer/dispatch-proposals/{x.id}", f"/customer/calls/{call.id}/matching", f"/customer/calls/{call.id}/dispatch"
    return [api("GET", path, call.rep.token)["state_version"] for path in paths]


def proposal_version(api, x):
    return api.sql("select version from proposals where proposal_id = %s", x.id)[0][0]


def saved_keys(api, who):
    return api.sql("select count(*) from idempotency_keys where user_id = %s", who.id)[0][0]


@pytest.mark.parametrize("ending", ["ACCEPTED", "DECLINED", "EXPIRED"])
def test_each_call_counts_its_own_state(api, spot, ending):
    """제안 이벤트는 호출마다 state_version만 올린다. 후보를 다시 확인할 version과 제안의 version은 그대로다."""
    a, b = pool_call(api, spot), pool_call(api, spot, east=0.06)
    start_at(api, a, 3, 17)
    found, = find(api, a, b)
    assert {p.call_id: p.version for p in found.parties} == {a.id: 3, b.id: 1}
    x = SimpleNamespace(a=a, b=b, id=save(api, found))

    names = ["group.proposed", *{"ACCEPTED": ("proposal.updated", "group.confirmed"), "DECLINED": ("proposal.updated", "group.closed"),
                                 "EXPIRED": ("group.closed",)}[ending]]

    def check(step):
        before = traces(api, x)
        for _ in range(2):  # 몇 번을 조회해도 바뀌지 않는다
            assert (shown(api, x, a), shown(api, x, b)) == ([17 + step] * 3, [step] * 3)
        assert traces(api, x) == before
        assert numbers(api, a, b) == [(3, 17 + step), (1, step)] and proposal_version(api, x) == 1
        for call, start in ((a, 17), (b, 0)):
            assert [(e[0], e[2]) for e in events(api, call.id)] == [(names[i], start + i + 1) for i in range(step)]
    check(1)
    if ending == "EXPIRED":
        expire(api, x)
        assert close(api, x) == 1 and state(api, x) == ("CLOSED", "REP_TIMEOUT")
        check(2)
        return
    reply(api, x, a.rep)
    check(2)
    reply(api, x, b.rep, ending)
    assert state(api, x) == (("DRIVER_PENDING", None) if ending == "ACCEPTED" else ("CLOSED", "REP_REJECTED"))
    check(3)


def test_reply_still_compares_the_proposal_version(api, pair):
    x = pair()
    start_at(api, x.a, 1, 17)
    before = traces(api, x)
    reply(api, x, x.a.rep, status=409, error="VERSION_CONFLICT", version=17)
    for low in (0, -1):
        reply(api, x, x.a.rep, status=400, error="INVALID_REQUEST", version=low)
    assert traces(api, x) == before
    assert reply(api, x, x.a.rep, version=1)["version"] == 1
    assert numbers(api, x.a, x.b) == [(1, 18), (1, 2)] and proposal_version(api, x) == 1


def test_duplicate_replies_at_the_same_time_count_once(api, pair):
    x = pair()
    start_at(api, x.a, 1, 17)
    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(lambda who: reply(api, x, who), (x.a.rep, x.a.rep, x.b.rep, x.b.rep)))
    assert {(r["decision"], r["version"]) for r in replies} == {("ACCEPTED", 1)}
    assert replies[0] == replies[1] and replies[2] == replies[3]  # 키가 달라도 처음 응답 그대로다
    assert state(api, x) == ("DRIVER_PENDING", None) and proposal_version(api, x) == 1
    assert [kinds(api, x).count(kind) for kind in ("REP_ACCEPTED", "ALL_ACCEPTED", "DRIVER_SEARCH_REQUESTED")] == [2, 1, 1]
    assert numbers(api, x.a, x.b) == [(1, 19), (1, 3)]
    assert ([e[2] for e in events(api, x.a.id)], [e[2] for e in events(api, x.b.id)]) == ([1, 18, 19], [1, 2, 3])


def test_preferences_compare_the_state_version(api, spot):
    call, headers = pool_call(api, spot), key()
    start_at(api, call, 5, 0)

    def conditions():
        return api.sql("select k.walk_limit, k.wait_limit, c.wait_limit_at - c.requested_at from calls c join call_conditions k using (call_id)"
                       " where call_id = %s", call.id)
    edit(api, call, -1, 400, "INVALID_REQUEST", walk_limit_minutes=3)
    for wrong in (1, 5):  # 5는 후보를 다시 확인할 version이다
        edit(api, call, wrong, 409, "VERSION_CONFLICT", walk_limit_minutes=3)
    assert numbers(api, call) == [(5, 0)] and events(api, call.id) == [] and conditions() == [(5, 30, None)]

    first = edit(api, call, 0, headers=headers, walk_limit_minutes=3, wait_limit_minutes=40)
    assert first["state_version"] == 1 and numbers(api, call) == [(6, 1)] and conditions() == [(3, 40, minutes(40))]
    edit(api, call, 0, 409, "VERSION_CONFLICT", walk_limit_minutes=4)
    assert numbers(api, call) == [(6, 1)] and conditions() == [(3, 40, minutes(40))]
    assert edit(api, call, 1, walk_limit_minutes=4)["state_version"] == 2
    # 그 사이 번호가 올라갔어도 같은 키에는 처음 결과를 주고 다시 바꾸지 않는다
    assert edit(api, call, 0, headers=headers, walk_limit_minutes=3, wait_limit_minutes=40) == first
    assert numbers(api, call) == [(7, 2)] and conditions() == [(4, 40, minutes(40))]
    assert [(e[0], e[2]) for e in events(api, call.id)] == [("matching.updated", 1), ("matching.updated", 2)]
    for path in ("matching", "dispatch"):
        assert api("GET", f"/customer/calls/{call.id}/{path}", call.rep.token)["state_version"] == 2


def stored(api, call):
    """조건 변경이 건드리는 줄 전부. 두 번호와 대기 마감은 calls에 있다."""
    rows = [api.sql(f"select * from {table} where call_id = %s", call.id) for table in ("calls", "call_conditions", "call_events")]
    return (rows, api.sql("select * from outbox where entity_key = %s order by outbox_id", call.id),
            api.sql("select * from idempotency_keys where user_id = %s order by key", call.rep.id))


@pytest.mark.parametrize("now", [0, 1])
def test_preferences_version_must_be_a_json_integer(api, spot, now):
    """파이썬에서는 False == 0, 1.0 == 1이다. 지금 번호와 같아 보여도 정수가 아니면 저장하지 않는다."""
    call, changes = pool_call(api, spot), {"walk_limit_minutes": 4, "wait_limit_minutes": 50}
    if now:
        edit(api, call, 0, walk_limit_minutes=3, wait_limit_minutes=40)
    before = stored(api, call)
    for wrong in (False, True, "0", "1", 0.0, 1.0, 0.5, 1.5, -1, None, "", [], {}):
        edit(api, call, wrong, 400, "INVALID_REQUEST", **changes)
        assert stored(api, call) == before, repr(wrong)
    assert edit(api, call, now, **changes)["state_version"] == now + 1
    after = stored(api, call)
    assert after != before
    edit(api, call, now, 409, "VERSION_CONFLICT", **changes)
    assert stored(api, call) == after


def test_wrong_version_type_does_not_close_the_ended_proposal(api, pair):
    """형식이 틀린 요청은 만료 정리보다 먼저 거절한다."""
    x = pair()
    expire(api, x)
    before = traces(api, x), stored(api, x.a), stored(api, x.b)
    assert numbers(api, x.a) == [(1, 1)] and state(api, x) == ("REP_PENDING", None)
    for wrong in (True, "1", 1.0):
        edit(api, x.a, wrong, 400, "INVALID_REQUEST", walk_limit_minutes=3)
        assert (traces(api, x), stored(api, x.a), stored(api, x.b)) == before, repr(wrong)


def converted(api, spot):
    """번호 전환을 끝낸 기존 호출. 전환 전에 조건을 바꿔 version 2와 2번 이벤트가 남았고, state_version은 그보다 큰 3이다.

    끝난 뒤의 값을 직접 넣는다. 서버가 번호를 저절로 맞춰 주지 않으며, 맞추는 절차는 여기서 확인하지 않는다.
    """
    call = pool_call(api, spot, walk_limit=3)
    add(api, "outbox", event_type="matching.updated", entity_kind="CALL", entity_key=call.id, state_version=2, payload="{}", dedupe_key=uuid.uuid4().hex)
    start_at(api, call, 2, 3)
    return call


def test_converted_call_counts_on_from_its_old_event(api, spot):
    call, headers = converted(api, spot), key()

    def seen():
        return [api("GET", f"/customer/calls/{call.id}/{path}", call.rep.token)["state_version"] for path in ("matching", "dispatch")]

    def refuse(*versions):
        before = stored(api, call)
        for old in versions:
            edit(api, call, old, 409, "VERSION_CONFLICT", walk_limit_minutes=5)
            assert stored(api, call) == before, old
    assert seen() == [3, 3]
    refuse(1, 2)
    first = edit(api, call, 3, headers=headers, walk_limit_minutes=4)
    assert first["state_version"] == 4 and seen() == [4, 4] and numbers(api, call) == [(3, 4)]
    refuse(1, 2, 3)
    assert edit(api, call, 4, walk_limit_minutes=6)["state_version"] == 5
    assert [e[2] for e in events(api, call.id)] == [2, 4, 5]
    after = stored(api, call)
    assert edit(api, call, 3, headers=headers, walk_limit_minutes=4) == first
    assert stored(api, call) == after


def test_saved_key_does_not_excuse_a_wrong_version_type(api, spot):
    """전환 전에는 문자열 번호도 받아 키를 저장했다. 그 키가 있어도 형식부터 거절하고, 정수로 고쳐 보내면 다른 내용으로 본다."""
    from core.auth import keyed_hash
    call, old, new = converted(api, spot), key(), key()
    path = f"/customer/calls/{call.id}/preferences"

    def body(version):
        return f'{{"version":{version},"walk_limit_minutes":3}}'.encode()

    def hashed(raw):
        return keyed_hash(f"PATCH /api/v1{path}?\n".encode() + raw)

    def send(version, headers, status=200, error=None):
        return api("PATCH", path, call.rep.token, status, error, content=body(version), headers={"Content-Type": "application/json", **headers})
    add(api, "idempotency_keys", user_id=call.rep.id, key=old["Idempotency-Key"], request_hash=hashed(body('"1"')), response='{"state_version": 2}')
    before = stored(api, call)
    for version, headers, status, error in (('"1"', old, 400, "INVALID_REQUEST"), (1, old, 409, "IDEMPOTENCY_KEY_REUSED"),
                                            (3, old, 409, "IDEMPOTENCY_KEY_REUSED"), (1, key(), 409, "VERSION_CONFLICT")):
        send(version, headers, status, error)
        assert stored(api, call) == before, (version, error)

    done = send(3, new)
    assert done["state_version"] == 4
    # 서버가 저장한 지문과 계산이 같다. 위에 넣은 옛 키의 지문도 실제 원문의 것이다
    assert api.sql("select request_hash from idempotency_keys where user_id = %s and key = %s", call.rep.id, new["Idempotency-Key"]) == [(hashed(body(3)),)]
    after = stored(api, call)
    for wrong in ('"3"', "3.0", "true"):
        send(wrong, new, 400, "INVALID_REQUEST")
        assert stored(api, call) == after, wrong
    send(4, new, 409, "IDEMPOTENCY_KEY_REUSED")
    assert send(3, new) == done and stored(api, call) == after


@pytest.mark.parametrize("is_same_key", [True, False])
def test_preferences_at_the_same_time_change_once(api, spot, is_same_key):
    call, shared = pool_call(api, spot), key()
    start_at(api, call, 5, 17)

    def go(walk):
        res = api.client.patch(f"/api/v1/customer/calls/{call.id}/preferences", json={"version": 17, "walk_limit_minutes": walk},
                               headers={"Authorization": f"Bearer {call.rep.token}", **(shared if is_same_key else key())})
        return res.status_code, res.json()["error"], res.json()["data"]
    with ThreadPoolExecutor(2) as pool, psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute("select 1 from calls where call_id = %s for update", (call.id,))
        asked = [pool.submit(go, walk) for walk in ((3, 3) if is_same_key else (3, 4))]
        assert not wait(asked, timeout=1).done  # 둘 다 요청한 뒤에 풀어 준다
        other.commit()
        first, second = sorted((a.result(timeout=10) for a in asked), key=lambda r: r[0])
    assert first[:2] == (200, None) and first[2]["state_version"] == 18
    assert second == (first if is_same_key else (409, "VERSION_CONFLICT", None))
    assert numbers(api, call) == [(6, 18)] and [(e[0], e[2]) for e in events(api, call.id)] == [("matching.updated", 18)]
    assert api.sql("select walk_limit from call_conditions where call_id = %s", call.id) == [(first[2]["preferences"]["walk_limit_minutes"],)]
    assert api.sql("select count(*) from call_events where call_id = %s", call.id) == [(1,)] and saved_keys(api, call.rep) == 1


def test_stale_preferences_still_close_the_ended_proposal(api, pair):
    """만료 정리는 먼저 커밋한다. 정리하며 번호가 올라 변경이 거절돼도 정리는 남는다."""
    x = pair()
    before = api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)["state_version"]
    expire(api, x)
    edit(api, x.a, before, 409, "VERSION_CONFLICT", walk_limit_minutes=3)
    assert state(api, x) == ("CLOSED", "REP_TIMEOUT") and details(api, x) == ["REP_TIMEOUT"] and holds(api, x) == 0
    assert numbers(api, x.a, x.b) == [(1, 2), (1, 2)] and saved_keys(api, x.a.rep) == 0
    for call in (x.a, x.b):
        assert [(e[0], e[2]) for e in events(api, call.id)] == [("group.proposed", 1), ("group.closed", 2)]
    assert api.sql("select walk_limit from call_conditions where call_id = %s", x.a.id) == [(5,)]
    assert edit(api, x.a, 2, walk_limit_minutes=3)["state_version"] == 3
    assert numbers(api, x.a, x.b) == [(2, 3), (1, 2)]


def fail_event(patch, nth):
    """nth번째 이벤트를 Outbox에 저장할 때 오류를 낸다.

    그 순간 같은 트랜잭션에서 보이는 {호출: (version, state_version, 그 번호의 이벤트가 있는지)}를 준다. 되돌릴 것이 정말 있었는지 확인하는 데 쓴다.
    """
    from matching import proposals
    real, tried, written = proposals.add_event, [], {}

    async def broken(conn, event, scope, scope_id, *args):
        tried.append(scope_id)
        if len(tried) < nth:
            return await real(conn, event, scope, scope_id, *args)
        cur = await conn.execute(
            "select c.call_id, c.version, c.state_version, exists (select 1 from outbox o where o.entity_key = c.call_id and o.state_version = c.state_version)"
            " from calls c where c.call_id = any(%s)", (tried,))
        written.update({call_id: tuple(rest) for call_id, *rest in await cur.fetchall()})
        raise RuntimeError("outbox")
    patch.setattr(proposals, "add_event", broken)
    return written


def test_creating_rolls_back_when_the_second_event_fails(api, spot, monkeypatch):
    a, b = pool_call(api, spot), pool_call(api, spot, east=0.06)
    start_at(api, a, 3, 17)
    found, = find(api, a, b)
    before, after = saved(api, spot, a, b), {a.id: (3, 18), b.id: (1, 1)}
    with monkeypatch.context() as patch:
        written = fail_event(patch, 2)
        with pytest.raises(RuntimeError, match="outbox"):
            save(api, found)
    first, second = sorted((a.id, b.id))
    assert written == {first: (*after[first], True), second: (*after[second], False)}
    assert saved(api, spot, a, b) == before and events(api, a.id, b.id) == []
    x = SimpleNamespace(a=a, b=b, id=save(api, found))
    assert numbers(api, a, b) == [(3, 18), (1, 1)] and kinds(api, x) == ["PROPOSED", "PROPOSED"]
    assert [(e[0], e[2]) for c in (a, b) for e in events(api, c.id)] == [("group.proposed", 18), ("group.proposed", 1)]


@pytest.mark.parametrize("decision, ended", [("ACCEPTED", ("DRIVER_PENDING", None)), ("DECLINED", ("CLOSED", "REP_REJECTED"))])
def test_reply_rolls_back_when_the_second_event_fails(api, pair, monkeypatch, decision, ended):
    x, headers = pair(), key()
    start_at(api, x.a, 3, 17)
    reply(api, x, x.a.rep)

    def everything():
        return (traces(api, x), saved_keys(api, x.b.rep), proposal_version(api, x),
                api.sql("select call_id, decision, replied_at, reply_receipt from offer_parties where proposal_id = %s order by call_id", x.id),
                owners(api, x.a, x.b), unfinished(api, x),
                api.sql("select expires_at from proposals where proposal_id = %s", x.id))
    before, after = everything(), {x.a.id: (3, 19), x.b.id: (1, 3)}
    with monkeypatch.context() as patch:
        written = fail_event(patch, 2)
        reply(api, x, x.b.rep, decision, 500, "INTERNAL_SERVER_ERROR", headers=headers)
    first, second = sorted((x.a.id, x.b.id))
    assert written == {first: (*after[first], True), second: (*after[second], False)}
    assert everything() == before and before[1] == 0
    done = reply(api, x, x.b.rep, decision, headers=headers)
    assert done["decision"] == decision and state(api, x) == ended
    assert reply(api, x, x.b.rep, decision, headers=headers) == done
    assert numbers(api, x.a, x.b) == [(3, 19), (1, 3)] and saved_keys(api, x.b.rep) == 1 and proposal_version(api, x) == 1
    assert ([e[2] for e in events(api, x.a.id)], [e[2] for e in events(api, x.b.id)]) == ([1, 18, 19], [1, 2, 3])


def test_closing_rolls_back_when_the_second_event_fails(api, pair, monkeypatch):
    x = pair()
    expire(api, x)
    before = traces(api, x)
    with monkeypatch.context() as patch:
        written = fail_event(patch, 2)
        with pytest.raises(RuntimeError, match="outbox"):
            close(api, x)
    first, second = sorted((x.a.id, x.b.id))
    assert written == {first: (1, 2, True), second: (1, 2, False)}
    assert traces(api, x) == before and state(api, x) == ("REP_PENDING", None)
    assert close(api, x) == 1 and numbers(api, x.a, x.b) == [(1, 2), (1, 2)] and holds(api, x) == 0


def test_preferences_roll_back_when_the_event_fails(api, spot, monkeypatch):
    call, headers = pool_call(api, spot), key()
    start_at(api, call, 5, 17)

    def everything():
        return (api.sql("select * from call_conditions where call_id = %s", call.id), api.sql("select wait_limit_at from calls where call_id = %s", call.id),
                numbers(api, call), events(api, call.id), api.sql("select count(*) from call_events where call_id = %s", call.id), saved_keys(api, call.rep))
    before, changes = everything(), {"walk_limit_minutes": 3, "wait_limit_minutes": 40}
    with monkeypatch.context() as patch:
        written = fail_event(patch, 1)
        edit(api, call, 17, 500, "INTERNAL_SERVER_ERROR", headers=headers, **changes)
    assert written == {call.id: (6, 18, False)}
    assert everything() == before and before[-1] == 0
    done = edit(api, call, 17, headers=headers, **changes)
    assert (done["state_version"], done["preferences"]["walk_limit_minutes"], done["preferences"]["wait_limit_minutes"]) == (18, 3, 40)
    assert edit(api, call, 17, headers=headers, **changes) == done
    assert numbers(api, call) == [(6, 18)] and [(e[0], e[2]) for e in events(api, call.id)] == [("matching.updated", 18)]
    assert saved_keys(api, call.rep) == 1


# 아래는 B와 잇는 계약: 후보 고르기, 확보, 인계


def two_calls(api, spot, size=1):
    a, b = pool_call(api, spot, size), pool_call(api, spot, east=0.06)
    found, = find(api, a, b)
    return a, b, found


def everything_about(api, spot, *calls):
    """제안을 만들다 실패하면 그대로여야 하는 것. 호출의 소유자와 이벤트도 본다."""
    return saved(api, spot, *calls), owners(api, *calls), events(api, *(c.id for c in calls))


def test_hold_gets_the_same_objects_after_the_offers(api, spot, dispatch):
    a, b, found = two_calls(api, spot, 2)
    pickup_at = found.window.start_at + timedelta(seconds=120)
    for call, seconds in ((a, 717.4), (b, 699.9)):
        api.sql("update calls set requested_at = %s where call_id = %s", pickup_at - timedelta(seconds=seconds), call.id)
    selected = register(api, found)
    x = SimpleNamespace(id=save(api, found, selected=selected))
    asked, = dispatch.held
    assert asked.candidate is found and asked.selected is selected and asked.pickup_at == pickup_at
    assert {call: (rep, wait) for call, rep, _, wait in asked.offers} == {a.id: (a.rep.participant, 717), b.id: (b.rep.participant, 699)}
    assert dict(api.sql("select call_id, wait from offer_parties where proposal_id = %s", x.id)) == {a.id: 717, b.id: 699}
    for call in (a, b):  # DB에는 두 값이 있지만 화면에는 보내지 않는다
        assert api("GET", f"/customer/dispatch-proposals/{x.id}", call.rep.token)["wait_seconds"] is None
    assert dispatch.jobs == [None, selected.job_id]


def test_plan_keeps_the_exact_times(api, pair):
    x = pair()

    def saved_times():
        return api.sql("select p.expires_at, r.expires_at from proposals p join reservations r using (proposal_id) where proposal_id = %s", x.id)[0]
    plan = api.sql("select route_plan from proposals where proposal_id = %s", x.id)[0][0]
    held_at, respond_by, until = (datetime.fromisoformat(plan[name]) for name in ("held_at", "respond_by", "total_expires_at"))
    assert (respond_by - held_at, until - held_at) == (timedelta(seconds=45), timedelta(seconds=90))
    assert saved_times() == (respond_by, until)
    reply(api, x, x.a.rep)
    assert saved_times() == (respond_by, until)
    reply(api, x, x.b.rep)
    assert saved_times() == (until, until)


@pytest.mark.parametrize("spoil", [
    lambda h: None, lambda h: {"outcome": "APPLIED"},
    lambda h: replace(h, respond_by=h.held_at + timedelta(seconds=46)), lambda h: replace(h, hold_expires_at=h.held_at + timedelta(seconds=91)),
    lambda h: replace(h, hold_expires_at=h.held_at + timedelta(seconds=30)),  # 대표 응답 마감이 점유보다 늦다
    lambda h: replace(h, respond_by=h.held_at), lambda h: replace(h, held_at=h.held_at - minutes(1)), lambda h: replace(h, held_at=h.held_at + minutes(1)),
    lambda h: replace(h, respond_by=h.respond_by.replace(tzinfo=None)), lambda h: replace(h, respond_by=h.respond_by.isoformat())])
def test_wrong_hold_undoes_everything(api, spot, dispatch, spoil):
    a, b, found = two_calls(api, spot)
    before = everything_about(api, spot, a, b)
    dispatch.spoil = spoil
    with pytest.raises(ValueError):
        save(api, found)
    assert len(dispatch.held) == 1 and everything_about(api, spot, a, b) == before
    dispatch.spoil = None
    save(api, found)


@pytest.mark.parametrize("outcome", ["REPLAY", "REJECTED", "DEFERRED"])
def test_hold_that_was_not_applied_undoes_everything(api, spot, dispatch, outcome):
    from matching.proposals import StaleCandidate
    a, b, found = two_calls(api, spot)
    before = everything_about(api, spot, a, b)

    def refuse(_):
        raise StaleCandidate(outcome)
    dispatch.spoil = refuse  # 칸과 호출을 쓴 뒤에 난 예외다
    with pytest.raises(StaleCandidate, match=outcome):
        save(api, found)
    assert len(dispatch.held) == 1 and everything_about(api, spot, a, b) == before


def test_hold_must_own_both_calls_and_respect_the_quote(api, spot, dispatch):
    a, b, found = two_calls(api, spot)
    before = everything_about(api, spot, a, b)
    dispatch.is_owner_set = False
    with pytest.raises(ValueError, match="두 호출"):
        save(api, found)
    assert everything_about(api, spot, a, b) == before
    dispatch.is_owner_set = True
    with pytest.raises(ValueError, match="한도"):  # 견적은 60초 뒤에 끝나는데 90초를 잡았다
        save(api, found, expires_at=datetime.now(timezone.utc) + timedelta(seconds=60))
    assert everything_about(api, spot, a, b) == before


def test_only_calls_of_the_selected_job_are_proposed(api, spot, dispatch):
    from matching.proposals import StaleCandidate
    a, b, found = two_calls(api, spot)
    old, new = register(api, found), register(api, found)
    before = everything_about(api, spot, a, b)
    with pytest.raises(StaleCandidate, match="작업"):
        save(api, found, selected=old)
    api.sql("update calls set dispatch_job_id = %s where call_id = %s", old.job_id, a.id)  # 한 호출만 다른 작업의 것이다
    for selected in (old, new, SimpleNamespace(job_id=None)):
        with pytest.raises(StaleCandidate, match="작업"):
            save(api, found, selected=selected)
    assert dispatch.held == [] and everything_about(api, spot, a, b) == before
    save(api, found)


def test_kept_pair_is_left_to_dispatch(api, spot, dispatch):
    from matching.proposals import StaleCandidate
    a, b, found = two_calls(api, spot)
    other, selected = pool_call(api, spot), register(api, found)
    dispatch.kept = {a.id, b.id}
    assert find(api, a, b, other) == ()
    with pytest.raises(StaleCandidate):
        save(api, found, selected=selected)
    assert dispatch.held == [] and dispatch.jobs[-1] == selected.job_id
    dispatch.kept = set()
    save(api, found, selected=selected)


def test_missing_waiting_groups_is_unavailable(api, spot, dispatch, monkeypatch):
    from core.http import ApiError
    from dispatch import search
    a, b, found = two_calls(api, spot)
    selected, before = register(api, found), everything_about(api, spot, a, b)
    monkeypatch.delattr(search, "waiting_groups")
    for act in (lambda: find(api, a, b), lambda: save(api, found, selected=selected)):
        with pytest.raises(ApiError) as failed:
            act()
        assert (failed.value.status_code, failed.value.error) == (503, "DISPATCH_UNAVAILABLE")
    assert dispatch.held == [] and everything_about(api, spot, a, b) == before


def test_only_the_unmapped_zone_is_left_out(api, spot):
    from matching import repository
    unmapped, unmapped_point = make_zone(api, spot.lat + 0.0005, is_mapped=False)
    zone, point = make_zone(api, spot.lat + 0.001)
    a, b = pool_call(api, spot), pool_call(api, spot, east=0.06)
    requests, points = run(api, lambda conn: repository.load_requests(conn, [a.id, b.id]))
    assert [{p.pickup_point_id for p in q.pickups} for q in requests] == [{spot.point, point}] * 2
    assert points[point] == pytest.approx((spot.lat + 0.001, 127)) and points[spot.point] == pytest.approx((spot.lat, 127))
    assert points.keys().isdisjoint({unmapped, unmapped_point, zone, spot.zone})
    assert {c.pickup_point_id for c in find(api, a, b)} == {spot.point, point}


def test_pair_excluded_by_dispatch_is_not_proposed(api, pair):
    from matching.proposals import StaleCandidate
    x = pair(hold=20)
    expire(api, x)
    assert close(api, x) == 1 and len(find(api, x.a, x.b)) == 1
    low, high = sorted((x.a.id, x.b.id))
    add(api, "dispatch_exclusions", call_lo=low, call_hi=high, proposal_id=x.id)
    assert find(api, x.a, x.b) == ()
    with pytest.raises(StaleCandidate):
        save(api, x.found)


@pytest.mark.parametrize("change", [
    "update party_members set dropoff = 'SRID=4326;POINT(127.2 33)' where party_id = (select party_id from calls where call_id = %s)",
    "update party_members set pool_consent_at = null where party_id = (select party_id from calls where call_id = %s)",
    "update calls set wait_limit_at = now() + interval '90 seconds' where call_id = %s"])  # 승차는 120초 뒤다
def test_party_that_changed_without_a_new_version_is_not_proposed(api, spot, dispatch, change):
    from matching.proposals import StaleCandidate
    a, b, found = two_calls(api, spot)
    api.sql(change, b.id)
    before = everything_about(api, spot, a, b)
    with pytest.raises(StaleCandidate):
        save(api, found)
    assert dispatch.held == [] and everything_about(api, spot, a, b) == before


def test_new_key_gets_the_first_receipt(api, pair):
    x, headers = pair(), key()
    first = reply(api, x, x.a.rep, headers=headers)
    reply(api, x, x.b.rep)
    assert consume(api, x) == x.id
    before = traces(api, x)
    assert reply(api, x, x.a.rep) == first and first["status"] == "REP_PENDING"
    # 처음 응답을 남기지 않은 옛 줄은 지금 상태로 지어내지 않는다. 같은 키는 키에 남은 것을 준다
    api.sql("update offer_parties set reply_receipt = null where proposal_id = %s and call_id = %s", x.id, x.a.id)
    for decision in ("ACCEPTED", "DECLINED"):
        reply(api, x, x.a.rep, decision, 409, "PROPOSAL_ALREADY_RESPONDED")
    assert reply(api, x, x.a.rep, headers=headers) == first and traces(api, x) == before


def test_trip_is_hidden_until_the_call_is_confirmed(api, agreed):
    x, driver = agreed, make_shift(api)
    trip = add(api, "trips", shift_id=driver.shift, final_proposal_id=x.id, plate_shown=driver.plate)
    add(api, "trip_parties", trip_id=trip, accepted_proposal_id=x.id, call_id=x.a.id, pin_ref=uuid.uuid4().hex)
    seen = api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)
    assert (seen["call_status"], seen["dispatch_status"], seen["trip"]) == ("PROVISIONAL", "WAITING_DRIVER", None)
    assert api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)["matching_status"] == "DISPATCHING"


def exclusions(api, x):
    return api.sql("select count(*) from dispatch_exclusions where proposal_id = %s", x.id)[0][0]


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("stage", ["REP_PENDING", "DRIVER_PENDING", "HANDED_OVER"])
def test_cancel_comes_before_the_deadline_until_the_hand_over(api, pair, stage, is_expired):
    x = pair()
    if stage != "REP_PENDING":
        reply(api, x, x.a.rep)
        reply(api, x, x.b.rep)
    if stage == "HANDED_OVER":
        assert consume(api, x) == x.id
    cancel(api, x.a)
    if is_expired:
        expire(api, x)
    before = traces(api, x)
    if stage == "HANDED_OVER":  # 넘긴 뒤의 취소와 마감은 B가 처리한다
        assert close(api, x) == 0 and traces(api, x) == before and state(api, x) == ("DRIVER_PENDING", None)
        return
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"]
    assert owners(api, x.a, x.b) == [("CANCELED", None), ("REQUESTED", None)]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0
    assert [events(api, c.id)[-1][0] for c in (x.a, x.b)] == ["group.closed"] * 2


def refuse_driver(dispatch, error):
    """기사 요청 줄을 쓴 뒤에 예외를 낸다."""
    async def refuse():
        raise error
    dispatch.before_commit = refuse


def test_deferred_hand_over_is_tried_again(api, agreed, dispatch):
    from matching.proposals import HandoffDeferred
    x, before = agreed, traces(api, agreed)
    refuse_driver(dispatch, HandoffDeferred("ETA_UNKNOWN"))
    for _ in range(2):
        assert consume(api, x) is None
        assert rounds(api, x) == [] and unfinished(api, x) == 1 and traces(api, x) == before
        assert owners(api, x.a, x.b) == [("PROVISIONAL", x.id)] * 2
    dispatch.before_commit = None
    assert consume(api, x) == x.id and rounds(api, x) == [(1, 1)] and unfinished(api, x) == 0
    assert traces(api, x) == before and dispatch.supplies[-1] is SUPPLY  # 넘긴 것은 호출에 따로 알리지 않는다


@pytest.mark.parametrize("reason", ["NO_DRIVER", "RECHECK_FAILED"])
def test_closed_hand_over_tells_each_call_once(api, agreed, dispatch, reason):
    """a는 대기 한도가 지나 끝나고 b는 다시 상대를 찾는다."""
    from core.http import utc_z
    from matching.proposals import HandoffClosed
    x = agreed
    api.sql("update calls set wait_limit_at = now() - interval '1 second' where call_id = %s", x.a.id)
    start_at(api, x.a, 2, 20)
    start_at(api, x.b, 1, 40)
    old = {c.id: len(events(api, c.id)) for c in (x.a, x.b)}
    refuse_driver(dispatch, HandoffClosed(reason))
    assert consume(api, x) is None
    assert state(api, x) == ("CLOSED", reason) and details(api, x) == [reason]
    assert rounds(api, x) == [] and holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0
    assert owners(api, x.a, x.b) == [("UNMATCHED", None), ("REQUESTED", None)] and numbers(api, x.a, x.b) == [(2, 22), (1, 41)]
    limit = utc_z(api.sql("select wait_limit_at from calls where call_id = %s", x.a.id)[0][0])

    def new_events(call):
        return [(e[0], e[2], e[3]) for e in events(api, call.id)[old[call.id]:]]

    def failed(status, wait_limit_at):
        return {"proposal_id": x.id, "close_reason": reason, "call_status": status, "wait_limit_at": wait_limit_at}
    assert [e[:2] for e in new_events(x.a)] == [("call.unmatched", 21), ("dispatch.failed", 22)]
    assert new_events(x.a)[1][2] == failed("UNMATCHED", limit)
    assert new_events(x.b) == [("dispatch.failed", 41, failed("REQUESTED", None))]
    before = traces(api, x)
    assert consume(api, x) is None and close(api, x) == 0 and traces(api, x) == before


@pytest.mark.parametrize("case", ["event", "release", "reason"])
def test_closed_hand_over_rolls_back_as_a_whole(api, agreed, dispatch, monkeypatch, case):
    from matching.proposals import HandoffClosed
    x, before = agreed, (traces(api, agreed), owners(api, agreed.a, agreed.b))
    refuse_driver(dispatch, HandoffClosed("OTHER" if case == "reason" else "NO_DRIVER"))
    dispatch.is_broken = case == "release"
    with monkeypatch.context() as patch:
        if case == "event":
            fail_event(patch, 2)
        with pytest.raises(HandoffClosed if case == "reason" else RuntimeError):
            consume(api, x)
    assert (traces(api, x), owners(api, x.a, x.b)) == before and rounds(api, x) == [] and unfinished(api, x) == 1
    dispatch.is_broken = False
    refuse_driver(dispatch, HandoffClosed("NO_DRIVER"))
    assert consume(api, x) is None and state(api, x) == ("CLOSED", "NO_DRIVER") and unfinished(api, x) == 0


def make_proposal(api, *calls, status="REP_PENDING", left=1, plan="{}"):
    """호출과 칸을 쥔 다른 제안. 마감은 left분 뒤다."""
    now = datetime.now(timezone.utc)
    y = add(api, "proposals", pickup_at=now + minutes(5), expires_at=now + minutes(left), status=status, route_plan=plan, entrance="동문")
    api.sql("with b as (insert into bays (zone_id, bay_no, status) values ((select min(zone_id) from dispatch_pickup_policy"
            " where pickup_point_id = 'POINT-' || zone_id), %s, 'OPEN') returning bay_id)"
            " insert into reservations (bay_id, proposal_id, start_at, end_at, seat_count, status, expires_at)"
            " select bay_id, %s::text, %s::timestamptz, %s::timestamptz, 2, 'HELD', %s::timestamptz from b",
            str(next(bays)), y, now + minutes(5), now + minutes(10), now + minutes(left))
    for call in calls:
        add(api, "offer_parties", proposal_id=y, call_id=call.id, rep_id=call.rep.participant, solo_est=15000, pooled_est=9000, detour=0, wait=0)
        api.sql("update calls set status = 'PROVISIONAL', active_proposal_id = %s where call_id = %s", y, call.id)
    return SimpleNamespace(id=y)


def call_rows(api, *calls):
    return [api.sql("select * from calls where call_id = %s", c.id) for c in calls]


@pytest.mark.parametrize("is_consumed", [True, False])
@pytest.mark.parametrize("is_taken", [True, False])
def test_old_job_ends_without_touching_what_it_does_not_own(api, agreed, is_taken, is_consumed):
    """두 호출이 이미 새 제안의 것이거나, 호출을 쥐기 전에 만든 옛 제안이다."""
    x = agreed
    y = make_proposal(api, x.a, x.b) if is_taken else None
    if not is_taken:
        api.sql("update calls set status = 'REQUESTED', active_proposal_id = null where call_id = any(%s)", [x.a.id, x.b.id])
    if not is_consumed:
        expire(api, x)
    before = traces(api, x), call_rows(api, x.a, x.b)
    assert (consume(api, x) is None) if is_consumed else (close(api, x) == 0)
    assert unfinished(api, x) == 0 and rounds(api, x) == [] and (traces(api, x), call_rows(api, x.a, x.b)) == before
    seen = [api("GET", f"/customer/calls/{x.a.id}/{path}", x.a.rep.token) for path in ("matching", "dispatch")]
    assert (seen[0]["matching_status"], seen[1]["dispatch_status"]) == (("PROPOSED", "WAITING_REPRESENTATIVES") if is_taken else ("SEARCHING", "SEARCHING"))
    for one in seen:
        assert (one["proposal"] and one["proposal"]["proposal_id"]) == (y and y.id)
    assert (traces(api, x), call_rows(api, x.a, x.b)) == before


def test_closing_leaves_the_call_that_moved_on(api, agreed):
    """a만 새 제안으로 갔다. 옛 제안은 닫고 b만 푼다."""
    x = agreed
    y = make_proposal(api, x.a)
    before, count_b = (call_rows(api, x.a), events(api, x.a.id), state(api, y)), len(events(api, x.b.id))
    assert consume(api, x) is None and rounds(api, x) == [] and unfinished(api, x) == holds(api, x) == 0
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]
    assert owners(api, x.a, x.b) == [("PROVISIONAL", y.id), ("REQUESTED", None)]
    assert (call_rows(api, x.a), events(api, x.a.id), state(api, y)) == before
    assert [e[0] for e in events(api, x.b.id)[count_b:]] == ["group.closed"]


def test_solo_proposal_is_left_to_dispatch(api, spot):
    call = pool_call(api, spot)
    api.sql("update calls set mode = 'SOLO' where call_id = %s", call.id)
    y = make_proposal(api, call, status="DRIVER_PENDING", left=-1)
    before = call_rows(api, call), state(api, y), kinds(api, y), events(api, call.id)
    assert close(api, y) == 0 and consume(api, y) is None
    assert api("GET", f"/customer/calls/{call.id}/dispatch", call.rep.token)["dispatch_status"] == "WAITING_DRIVER"
    assert (call_rows(api, call), state(api, y), kinds(api, y), events(api, call.id)) == before


def test_waiting_consumers_request_a_driver_once(api, agreed):
    x = agreed
    assert queue(api, *[lambda: consume(api, x)] * 3) == [x.id, None, None]
    assert rounds(api, x) == [(1, 1)] and unfinished(api, x) == 0


def test_cancel_wins_over_the_waiting_consumers(api, agreed):
    x = agreed
    assert queue(api, *[lambda: consume(api, x)] * 2, meanwhile=lambda holder: cancel(holder, x.a)) == [None, None]
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and rounds(api, x) == [] and holds(api, x) == unfinished(api, x) == 0
    for call in (x.a, x.b):
        assert [e[0] for e in events(api, call.id)].count("group.closed") == 1


@pytest.mark.parametrize("is_close_first", [True, False])
def test_expiry_and_hand_over_in_line_close_once(api, agreed, is_close_first):
    x = agreed
    expire(api, x)
    steps = [lambda: close(api, x), lambda: consume(api, x)]
    done = queue(api, *(steps if is_close_first else steps[::-1]))
    assert done == ([1, None] if is_close_first else [None, 0])
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["DEADLINE_PASSED"] and rounds(api, x) == []
    for call in (x.a, x.b):
        assert [e[0] for e in events(api, call.id)].count("group.closed") == 1


def test_waiting_duplicate_replies_get_one_receipt(api, pair):
    x = pair()
    first, second = queue(api, *[lambda: reply(api, x, x.a.rep)] * 2)
    assert first == second and kinds(api, x).count("REP_ACCEPTED") == 1
    assert [e[0] for e in events(api, x.a.id)] == ["group.proposed", "proposal.updated"]


# 아래는 칸을 먼저 잃은 제안, 호출을 쥔 근거가 없는 옛 제안, 확보 시각


def closed_events(api, *calls):
    return [[e[0] for e in events(api, c.id)].count("group.closed") for c in calls]


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("path", ["proposal", "matching", "dispatch", "sweep"])
@pytest.mark.parametrize("change", [
    "delete from reservations where proposal_id = %s", "update reservations set status = 'RELEASED' where proposal_id = %s",
    "update reservations set expires_at = now() - interval '5 seconds' where proposal_id = %s"])  # 대표 응답 마감보다 먼저 끝났다
def test_hold_lost_before_the_deadline_is_not_a_timeout(api, pair, change, path, is_expired):
    x = pair()
    reply(api, x, x.a.rep)
    if is_expired:
        expire(api, x)
    api.sql(change, x.id)
    if path == "sweep":
        assert close(api, x) == 1
    elif path == "proposal":
        seen = api("GET", f"/customer/dispatch-proposals/{x.id}", x.b.rep.token)
        assert (seen["status"], seen["close_reason"], seen["is_response_required"]) == ("CLOSED", "RECHECK_FAILED", False)
    else:
        assert api("GET", f"/customer/calls/{x.b.id}/{path}", x.b.rep.token)[f"{path}_status"] == "SEARCHING"
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert closed_events(api, x.a, x.b) == [1, 1] and holds(api, x) == exclusions(api, x) == 0
    assert owners(api, x.a, x.b) == [("REQUESTED", None)] * 2
    before = traces(api, x)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_CLOSED")
    assert close(api, x) == 0 and traces(api, x) == before and len(find(api, x.a, x.b)) == 1


@pytest.mark.parametrize("accepted", [0, 1])
@pytest.mark.parametrize("held", [30, -15, -60])  # 점유가 살아 있다, 늦게 정리해 점유도 끝났다, 마감과 함께 끝났다
def test_no_reply_is_a_timeout_however_late_it_is_closed(api, pair, held, accepted):
    x, now = pair(), datetime.now(timezone.utc)
    if accepted:
        reply(api, x, x.a.rep)
    api.sql("update proposals set expires_at = %s where proposal_id = %s", now - timedelta(seconds=60), x.id)
    api.sql("update reservations set expires_at = %s where proposal_id = %s", now + timedelta(seconds=held), x.id)
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "REP_TIMEOUT") and details(api, x) == ["REP_TIMEOUT"]
    assert closed_events(api, x.a, x.b) == [1, 1] and holds(api, x) == 0 and exclusions(api, x) == 1
    assert find(api, x.a, x.b) == ()


@pytest.mark.parametrize("answer, is_kept, is_expired, detail", [
    (False, True, True, "REP_TIMEOUT"), (False, True, False, "HOLD_LOST"), (True, False, True, "HOLD_LOST"), (True, False, False, "HOLD_LOST")])
def test_port_answer_and_saved_reservation_are_told_apart(api, pair, dispatch, monkeypatch, answer, is_kept, is_expired, detail):
    x = pair()

    async def is_held(conn, proposal_id):
        return answer
    monkeypatch.setattr(dispatch, "is_held", is_held)
    if is_expired:
        expire(api, x)
    if not is_kept:
        api.sql("delete from reservations where proposal_id = %s", x.id)
    reply(api, x, x.a.rep, status=409, error="PROPOSAL_EXPIRED" if detail == "REP_TIMEOUT" else "PROPOSAL_CLOSED")
    assert details(api, x) == [detail] and exclusions(api, x) == (1 if detail == "REP_TIMEOUT" else 0)


def lose_hold(dispatch, monkeypatch):
    """칸 예약은 그대로 둔 채 B가 점유를 잃었다고 답하게 한다. 물어본 제안을 차례로 준다."""
    asked = []

    async def is_held(conn, proposal_id):
        asked.append(proposal_id)
        return False
    monkeypatch.setattr(dispatch, "is_held", is_held)
    return asked


@pytest.mark.parametrize("path", ["proposal", "matching", "dispatch"])
def test_each_view_closes_a_live_proposal_whose_hold_is_lost(api, pair, dispatch, monkeypatch, path):
    """예약은 HELD이고 마감 전이며 두 호출을 쥐고 있어도, B가 점유를 잃었다고 하면 어느 조회든 한 번만 닫는다."""
    x = pair()
    asked = lose_hold(dispatch, monkeypatch)
    assert holds(api, x) == 1 and seconds_left(api, x) > 0 and owners(api, x.a, x.b) == [("PROVISIONAL", x.id)] * 2

    def see():
        return api("GET", f"/customer/dispatch-proposals/{x.id}" if path == "proposal" else f"/customer/calls/{x.b.id}/{path}", x.b.rep.token)
    seen = see()
    if path == "proposal":
        assert (seen["status"], seen["close_reason"], seen["is_response_required"]) == ("CLOSED", "RECHECK_FAILED", False)
    else:
        assert (seen[f"{path}_status"], seen["proposal"]["status"], seen["proposal"]["close_reason"]) == ("SEARCHING", "CLOSED", "RECHECK_FAILED")
    assert asked == [x.id] and seconds_left(api, x) > 0  # 마감 전에 닫았다
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert closed_events(api, x.a, x.b) == [1, 1] and holds(api, x) == exclusions(api, x) == 0
    assert owners(api, x.a, x.b) == [("REQUESTED", None)] * 2
    before = traces(api, x)
    see()
    assert asked == [x.id] and traces(api, x) == before and len(find(api, x.a, x.b)) == 1


def test_only_a_permitted_view_asks_about_a_live_proposal(api, pair, dispatch, monkeypatch):
    from matching import proposals
    x, other = pair(), person(api, "customer")
    asked, before = lose_hold(dispatch, monkeypatch), traces(api, x)
    api("GET", f"/customer/dispatch-proposals/{x.id}", other.token, 404, "PROPOSAL_NOT_FOUND")
    for path in ("matching", "dispatch"):
        api("GET", f"/customer/calls/{x.a.id}/{path}", other.token, 403, "NOT_CALL_MEMBER")
    assert close(api, x) == 0  # 조회가 아닌 정리는 멀쩡한 제안을 잠그지 않는다
    proposals.connect_dispatch(None)  # B가 없으면 묻지 못하므로 전처럼 그대로 보여 준다
    assert shown(api, x, x.a) == [1, 1, 1]
    assert asked == [] and traces(api, x) == before


def test_view_leaves_a_live_solo_proposal(api, spot):
    call = pool_call(api, spot)
    y = make_proposal(api, call)
    before = call_rows(api, call), state(api, y), kinds(api, y), holds(api, y), events(api, call.id)
    shown(api, y, call)
    assert (call_rows(api, call), state(api, y), kinds(api, y), holds(api, y), events(api, call.id)) == before


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("canceled", [1, 2])
def test_cancel_comes_before_a_lost_hold(api, pair, canceled, is_expired):
    x = pair()
    for call in (x.a, x.b)[:canceled]:
        cancel(api, call)
    api.sql("delete from reservations where proposal_id = %s", x.id)
    if is_expired:
        expire(api, x)
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"]
    assert owners(api, x.a, x.b) == [("CANCELED", None), ("CANCELED" if canceled == 2 else "REQUESTED", None)]
    assert closed_events(api, x.a, x.b) == [1, 1] and exclusions(api, x) == 0


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("is_taken", [False, True])
def test_waiting_proposal_without_a_claim_is_left_alone(api, pair, is_taken, is_expired):
    """두 호출이 모두 다른 제안의 것이거나, 호출을 쥐기 전에 만든 옛 제안이라 칸도 없다."""
    x = pair()
    y = make_proposal(api, x.a, x.b) if is_taken else None
    if not is_taken:
        api.sql("update calls set status = 'REQUESTED', active_proposal_id = null where call_id = any(%s)", [x.a.id, x.b.id])
        api.sql("delete from reservations where proposal_id = %s", x.id)
    if is_expired:
        expire(api, x)

    def everything():
        return traces(api, x), call_rows(api, x.a, x.b), y and (state(api, y), kinds(api, y), holds(api, y)), exclusions(api, x)
    before = everything()
    assert close(api, x) == 0
    for call in (x.a, x.b):
        seen = api("GET", f"/customer/dispatch-proposals/{x.id}", call.rep.token)
        assert (seen["status"], seen["is_response_required"]) == ("REP_PENDING", False)
        shown_status = [api("GET", f"/customer/calls/{call.id}/{path}", call.rep.token)[f"{path}_status"] for path in ("matching", "dispatch")]
        assert shown_status == (["PROPOSED", "WAITING_REPRESENTATIVES"] if is_taken else ["SEARCHING"] * 2)
        for decision in ("ACCEPTED", "DECLINED"):
            reply(api, x, call.rep, decision, 409, "PROPOSAL_CLOSED")
        assert saved_keys(api, call.rep) == 0
    assert everything() == before


def test_proposal_without_a_claim_does_not_use_up_the_limit(api, pair):
    from matching import proposals
    x = pair()
    old = make_proposal(api, x.a, x.b, left=-5)  # 마감이 더 이르지만 두 호출은 x가 쥐고 있다
    api.sql("update calls set active_proposal_id = %s where call_id = any(%s)", x.id, [x.a.id, x.b.id])
    expire(api, x)

    def sweep():
        return run(api, lambda conn: proposals.close_expired(conn, call_id=x.a.id, limit=1))
    assert (sweep(), sweep()) == (1, 0)
    assert state(api, x) == ("CLOSED", "REP_TIMEOUT") and state(api, old) == ("REP_PENDING", None)
    assert holds(api, old) == 1 and kinds(api, old) == []


OLD_PLAN = '{"total_expires_at": "2026-01-01T00:00:00+00:00"}'  # 칸을 잡은 시각을 남기기 전에 만든 제안의 것


@pytest.mark.parametrize("left", [1, -2])
@pytest.mark.parametrize("plan", ["{}", OLD_PLAN])
def test_canceled_old_proposal_is_left_alone(api, spot, plan, left):
    """두 호출이 모두 취소됐어도 칸을 잡았던 근거가 없으면 어느 길로도 닫거나 알리지 않는다."""
    a, b = pool_call(api, spot), pool_call(api, spot, east=0.06)
    x = SimpleNamespace(a=a, b=b, id=make_proposal(api, a, b, left=left, plan=plan).id)
    api.sql("delete from reservations where proposal_id = %s", x.id)
    for call in (a, b):
        cancel(api, call)
    before = traces(api, x), call_rows(api, a, b)
    assert close(api, x) == 0
    for call in (a, b):
        assert shown(api, x, call) == [0, 0, 0]
        seen = api("GET", f"/customer/dispatch-proposals/{x.id}", call.rep.token)
        assert (seen["status"], seen["is_response_required"]) == ("REP_PENDING", False)
        for decision in ("ACCEPTED", "DECLINED"):
            reply(api, x, call.rep, decision, 409, "PROPOSAL_CLOSED")
        assert saved_keys(api, call.rep) == 0
    assert (traces(api, x), call_rows(api, a, b)) == before and state(api, x) == ("REP_PENDING", None) and exclusions(api, x) == 0


def test_canceled_old_proposal_does_not_use_up_the_limit(api, pair):
    """같은 두 호출의 옛 제안이 마감은 더 이르지만, 칸을 잡았던 지금 제안만 취소로 닫는다."""
    from matching import proposals
    x = pair()
    old = make_proposal(api, x.a, x.b, left=-5, plan=OLD_PLAN)
    for call in (x.a, x.b):
        cancel(api, call)
    api.sql("delete from reservations where proposal_id = any(%s)", [x.id, old.id])
    expire(api, x)

    def sweep():
        return run(api, lambda conn: proposals.close_expired(conn, call_id=x.a.id, limit=1))
    assert (sweep(), sweep()) == (1, 0)
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"]
    assert state(api, old) == ("REP_PENDING", None) and kinds(api, old) == []
    assert closed_events(api, x.a, x.b) == [1, 1] and numbers(api, x.a, x.b) == [(1, 2), (1, 2)]


@pytest.mark.parametrize("is_consumed", [True, False])
@pytest.mark.parametrize("is_current", [True, False])
def test_both_canceled_before_the_hand_over(api, agreed, is_current, is_consumed):
    """칸을 잡았던 제안은 취소로 닫고, 근거가 없는 옛 제안은 남은 일만 끝낸다."""
    x = agreed
    if not is_current:
        api.sql("update proposals set route_plan = %s where proposal_id = %s", OLD_PLAN, x.id)
    for call in (x.a, x.b):
        cancel(api, call)
    api.sql("delete from reservations where proposal_id = %s", x.id)
    before = traces(api, x), call_rows(api, x.a, x.b)
    if is_consumed:
        assert consume(api, x) is None
    else:
        assert close(api, x) == (1 if is_current else 0)
    assert unfinished(api, x) == 0 and rounds(api, x) == []
    if is_current:
        assert state(api, x) == ("CLOSED", "CALL_CANCELED") and closed_events(api, x.a, x.b) == [1, 1]
    else:
        assert (traces(api, x), call_rows(api, x.a, x.b)) == before and state(api, x) == ("DRIVER_PENDING", None)


@pytest.mark.parametrize("left, error", [(1, "PROPOSAL_CLOSED"), (-1, "PROPOSAL_EXPIRED")])
def test_waiting_solo_proposal_cannot_be_answered_here(api, spot, left, error):
    """한 일행뿐인 제안은 B의 것이다. 응답할 수 없다고 보여 주고, 응답해도 오류만 준다."""
    call = pool_call(api, spot)
    y = make_proposal(api, call, left=left)

    def everything():
        return (call_rows(api, call), api.sql("select * from proposals where proposal_id = %s", y.id), kinds(api, y), holds(api, y),
                api.sql("select * from offer_parties where proposal_id = %s", y.id), events(api, call.id), saved_keys(api, call.rep))
    before = everything()
    assert shown(api, y, call) == [0, 0, 0] and close(api, y) == 0
    seen = api("GET", f"/customer/dispatch-proposals/{y.id}", call.rep.token)
    assert (seen["status"], seen["is_representative"], seen["is_response_required"]) == ("REP_PENDING", True, False)
    for decision in ("ACCEPTED", "DECLINED"):
        reply(api, y, call.rep, decision, 409, error)
    assert everything() == before and before[-1] == 0


def test_waiting_proposal_that_lost_one_call_is_still_closed(api, pair):
    x = pair()
    y = make_proposal(api, x.a)
    before = call_rows(api, x.a), events(api, x.a.id), state(api, y), holds(api, y)
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]
    assert owners(api, x.a, x.b) == [("PROVISIONAL", y.id), ("REQUESTED", None)]
    assert (call_rows(api, x.a), events(api, x.a.id), state(api, y), holds(api, y)) == before
    assert closed_events(api, x.a, x.b) == [0, 1] and holds(api, x) == exclusions(api, x) == 0


# 아래는 한 일행의 줄을 잃은 현행 동승과, 그렇게 보면 안 되는 제안


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("is_taken", [False, True])
def test_waiting_pool_that_lost_an_offer_is_closed(api, pair, is_taken, is_expired):
    """마감 전에도 정리하고, 마감이 지났어도 대표가 답하지 않은 것으로 보지 않는다. b를 쥔 다른 제안은 그대로다."""
    x = pair()
    lose_offer(api, x)
    y = make_proposal(api, x.b) if is_taken else None
    if is_expired:
        expire(api, x)

    def others():
        return call_rows(api, x.b), events(api, x.b.id), y and (state(api, y), kinds(api, y), holds(api, y))
    before = others()
    assert (close(api, x), close(api, x)) == (1, 0)
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]
    assert owners(api, x.a) == [("REQUESTED", None)] and holds(api, x) == exclusions(api, x) == 0
    assert closed_events(api, x.a) == [1] and others() == before


def test_canceled_pool_that_lost_an_offer_is_closed(api, pair):
    """남은 호출까지 취소돼 쥔 호출이 없어도, 칸을 잡은 기록이 있으므로 칸을 푼다."""
    x = pair()
    lose_offer(api, x)
    cancel(api, x.a)
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"]
    assert owners(api, x.a, x.b) == [("CANCELED", None), ("REQUESTED", None)] and holds(api, x) == exclusions(api, x) == 0


@pytest.mark.parametrize("stage", ["CONSUMED", "EXPIRED", "HANDED_OVER"])
def test_agreed_pool_that_lost_an_offer(api, agreed, stage):
    """B에 넘기기 전이면 닫고, 이미 넘겼으면 B에 맡긴다."""
    x = agreed
    if stage == "HANDED_OVER":
        assert consume(api, x) == x.id
    lose_offer(api, x)
    if stage != "CONSUMED":
        expire(api, x)
    before = traces(api, x), call_rows(api, x.a, x.b)
    if stage == "HANDED_OVER":
        assert close(api, x) == 0 and consume(api, x) is None
        assert (traces(api, x), call_rows(api, x.a, x.b)) == before and rounds(api, x) == [(1, 1)]
        return
    assert (consume(api, x) is None) if stage == "CONSUMED" else (close(api, x) == 1)
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"] and rounds(api, x) == []
    assert owners(api, x.a, x.b) == [("REQUESTED", None)] * 2 and holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0


def test_pool_that_lost_an_offer_and_its_calls_is_left_alone(api, pair):
    """남은 호출도 쥐고 있지 않으면, 칸을 잡은 기록이 있어도 두 줄이 다 있을 때와 같이 그대로 둔다."""
    x = pair()
    lose_offer(api, x)
    api.sql("update calls set status = 'REQUESTED', active_proposal_id = null where call_id = %s", x.a.id)
    expire(api, x)
    before = traces(api, x), call_rows(api, x.a, x.b)
    assert close(api, x) == 0
    reply(api, x, x.a.rep, status=409, error="PROPOSAL_CLOSED")
    assert (traces(api, x), call_rows(api, x.a, x.b)) == before


HELD_TIMES = '"held_at": "2026-01-01T00:00:00+00:00", "respond_by": "2026-01-01T00:00:45+00:00"'


@pytest.mark.parametrize("left, error", [(1, "PROPOSAL_CLOSED"), (-1, "PROPOSAL_EXPIRED")])
@pytest.mark.parametrize("plan", [
    '{"parties": [{}, {}]}', '{"parties": [{}, {}], "held_at": null, "respond_by": null}', "{%s}" % HELD_TIMES,
    *('{%s, "parties": %s}' % (HELD_TIMES, parties) for parties in ("[{}]", "[{}, {}, {}]", "null", "2", '"ab"', '{"0": {}, "1": {}}'))])
def test_one_offer_without_the_pool_record_is_left_to_dispatch(api, spot, plan, left, error):
    """두 일행으로 칸을 잡은 기록이 온전하지 않으면 단독 제안으로 본다. parties가 배열이 아니어도 오류를 내지 않는다."""
    call = pool_call(api, spot)
    y = make_proposal(api, call, left=left, plan=plan)
    before = call_rows(api, call), state(api, y), kinds(api, y), holds(api, y), events(api, call.id)
    assert close(api, y) == 0
    reply(api, y, call.rep, status=409, error=error)
    assert (call_rows(api, call), state(api, y), kinds(api, y), holds(api, y), events(api, call.id)) == before


@pytest.mark.parametrize("total, respond, is_right", [(80, 3, False), (20, 3, False), (80, 45, True), (20, 20, True)])
def test_reply_deadline_must_be_exact(api, spot, dispatch, total, respond, is_right):
    a, b, found = two_calls(api, spot)
    before = everything_about(api, spot, a, b)
    dispatch.seconds = total
    dispatch.spoil = lambda h: replace(h, respond_by=h.held_at + timedelta(seconds=respond))
    if not is_right:
        with pytest.raises(ValueError, match="한도"):
            save(api, found)
        assert len(dispatch.held) == 1 and everything_about(api, spot, a, b) == before
        return
    plan = api.sql("select route_plan from proposals where proposal_id = %s", save(api, found))[0][0]
    held_at, respond_by, until = (datetime.fromisoformat(plan[name]) for name in ("held_at", "respond_by", "total_expires_at"))
    assert (respond_by - held_at, until - held_at) == (timedelta(seconds=respond), timedelta(seconds=total))


def test_replay_keeps_the_existing_proposals(api, spot, dispatch):
    from matching.proposals import StaleCandidate
    a, b, found = two_calls(api, spot)
    selected = register(api, found)
    x = SimpleNamespace(a=a, b=b, id=save(api, found, selected=selected))
    reply(api, x, a.rep)
    c, d, other = two_calls(api, spot)

    def everything():
        return (traces(api, x), call_rows(api, a, b), api.sql("select * from proposals where proposal_id = %s", x.id),
                api.sql("select * from offer_parties where proposal_id = %s order by call_id", x.id),
                api.sql("select * from reservations where proposal_id = %s", x.id), everything_about(api, spot, c, d))
    before = everything()
    with pytest.raises(StaleCandidate, match="작업"):  # 이미 제안한 작업을 다시 보냈다
        save(api, found, selected=selected)
    assert len(dispatch.held) == 1 and everything() == before

    def replay(_):
        raise StaleCandidate("REPLAY")
    dispatch.spoil = replay
    with pytest.raises(StaleCandidate, match="REPLAY"):
        save(api, other)
    assert len(dispatch.held) == 2 and everything() == before
    dispatch.spoil = None
    assert reply(api, x, b.rep)["is_all_accepted"] is True


def test_deferred_hand_over_takes_a_new_supply(api, agreed, dispatch):
    from matching import proposals
    x, before = agreed, traces(api, agreed)
    old, new = {"route_cost_version": "MAP-2", "etas": {}}, {"route_cost_version": "MAP-3", "etas": {}}

    def hand_over(supply):
        return run(api, lambda conn: proposals.consume_next(conn, x.id, supply=supply))
    refuse_driver(dispatch, proposals.HandoffDeferred("ETA_UNKNOWN"))
    assert hand_over(old) is None
    assert rounds(api, x) == [] and unfinished(api, x) == 1 and traces(api, x) == before
    dispatch.before_commit = None
    assert hand_over(new) == x.id
    assert len(dispatch.supplies) == 2 and dispatch.supplies[0] is old and dispatch.supplies[1] is new
    assert rounds(api, x) == [(1, 1)] and unfinished(api, x) == 0 and traces(api, x) == before
