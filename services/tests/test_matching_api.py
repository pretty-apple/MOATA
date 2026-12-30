"""실제 Postgres와 HTTP로 확인한다. 아직 없는 모듈(길찾기 결과, 요금, B의 호출 고르기와 칸 점유와 기사 요청)만 여기서 대신한다."""
import asyncio
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import psycopg
import pytest

import test_boarding
from test_boarding import add, events, key, make_shift, person

spots, bays = count(1), count(1)


@pytest.fixture(scope="module", autouse=True)
def own_numbers():
    """person과 make_shift가 쓰는 번호를 이 모듈에서만 따로 센다. 함께 세면 여기서 만든 사람 수만큼 밀려 test_drivers의 차량번호(1000부터)와 겹친다."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(test_boarding, "numbers", count(5000))
        yield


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
        return {"open": [i for i in ids if i not in self.kept], "kept": [tuple(sorted(self.kept))] if self.kept else []}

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
        hold = Hold(held_at, until, min(held_at + timedelta(seconds=45), until))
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
        p["attempts"] = []  # 기사 요청 회차는 시험용 표에만 있고 driver_requests에는 한 줄도 만들지 않는다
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
    """테스트마다 5km 넘게 떨어진 승차 구역을 써서 다른 테스트의 구역과 섞이지 않게 한다. 위도 90을 넘으면 되접혀 겹치므로 3000개까지 쓸 수 있게 남쪽에서 시작한다."""
    lat = -60 + next(spots) * 0.05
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
    """마감이 1초 전에 지난 것으로 만든다. 실제 배차로 확보한 제안은 마감만 바꾸면 손상이므로 확보한 때부터 함께 옮긴다."""
    if api.sql("select 1 from dispatch_events where proposal_id = %s and kind = 'HELD' limit 1", x.id):
        shift(api, x, api.sql("select expires_at - now() + interval '1 second' from proposals where proposal_id = %s", x.id)[0][0])
    else:
        api.sql("update proposals set expires_at = now() - interval '1 second' where proposal_id = %s", x.id)


def shift(api, x, gap):
    """확보한 시각과 거기서 센 마감을 모두 gap만큼 앞으로 옮긴다. 승차 시각, 견적, 대기 한도는 그대로다. 읽을 수 없는 값은 두고 간다."""
    plan = api.sql("select route_plan from proposals where proposal_id = %s", x.id)[0][0]
    if isinstance(plan, dict):
        for name in ("held_at", "respond_by", "total_expires_at"):
            try:
                plan[name] = (datetime.fromisoformat(plan[name]) - gap).isoformat()
            except (KeyError, TypeError, ValueError):
                pass
        api.sql("update proposals set route_plan = %s where proposal_id = %s", json.dumps(plan), x.id)
    api.sql("update proposals set expires_at = expires_at - %s where proposal_id = %s", gap, x.id)
    api.sql("update reservations set expires_at = expires_at - %s where proposal_id = %s", gap, x.id)
    api.sql("update dispatch_context set held_at = held_at - %s, rep_by = rep_by - %s where proposal_id = %s", gap, gap, x.id)
    api.sql("update dispatch_events set created_at = created_at - %s where proposal_id = %s and kind = 'HELD'", gap, x.id)


def cancel(api, call):
    """취소하는 쪽은 호출의 상태와 소유자를 함께 바꾼다."""
    api.sql("update calls set status = 'CANCELED', active_proposal_id = null where call_id = %s", call.id)


def owners(api, *calls):
    return [api.sql("select status, active_proposal_id from calls where call_id = %s", c.id)[0] for c in calls]


def kinds(api, x):
    """배차가 다시 등록하려고 남기는 CALL_RELEASED는 test_dispatch_reregistration이 본다."""
    return [kind for kind, in api.sql("select kind from dispatch_events where proposal_id = %s and kind <> 'CALL_RELEASED' order by created_at, dispatch_event_id", x.id)]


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


def add_representative(api, call):
    """옛 대표를 그대로 둔 채 동행도 대표로 만든다."""
    api.sql("update party_members set role = 'REPRESENTATIVE', invite_channel = null, invite_expires_at = null where participant_id = %s",
            call.people[1].participant)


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
    assert type(seen["wait_seconds"]) is int
    assert [(seen["wait_seconds"],)] == api.sql("select wait from offer_parties where proposal_id = %s and call_id = %s", x.id, x.a.id)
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
    assert [(e[0], e[3]["status"]) for e in sent] == [("proposal.created", "REP_PENDING"), ("proposal.updated", "REP_PENDING"),
                                                     ("proposal.updated", "DRIVER_PENDING")]
    assert [e[2] for e in sent] == [1, 2, 3] and numbers(api, x.a, x.b) == [(1, 3), (1, 3)]
    assert owners(api, x.a, x.b) == [("PROVISIONAL", x.id)] * 2 and rounds(api, x) == []  # 기사는 consume_next가 찾는다
    # 새 키로 같은 결정을 다시 보내면 지금 결과를, 다른 결정이면 오류를 준다
    now = {name: second[name] for name in ("status", "is_all_accepted", "expires_at")}
    assert reply(api, x, x.b.rep) == second and reply(api, x, x.a.rep) == {**first, **now}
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
    again = reply(api, x, x.a.rep)  # 내 결정은 그대로고 상태는 지금 것이다
    assert again == {**first, "status": "CLOSED", "close_reason": "REP_REJECTED"} and again["decision"] == "ACCEPTED"
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_ALREADY_RESPONDED")
    assert holds(api, x) == 0 and details(api, x) == ["REP_REJECTED"] and owners(api, x.a, x.b) == [("REQUESTED", None)] * 2
    assert [(e[0], e[3]["status"]) for e in events(api, x.a.id)] == [("proposal.created", "REP_PENDING"), ("proposal.updated", "REP_PENDING"),
                                                                     ("proposal.updated", "CLOSED")]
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
        async def crash_while_another_tries():  # 처리하는 동안 다른 소비자는 기다리지 않고 그냥 지나간다
            dispatch.before_commit = None
            rivals.append(pool.submit(consume, api, x).result(timeout=10))
            raise RuntimeError
        dispatch.before_commit = crash_while_another_tries
        with pytest.raises(RuntimeError):
            consume(api, x)
    assert rivals == [None] and rounds(api, x) == [] and unfinished(api, x) == 1
    assert consume(api, x) == x.id  # 죽은 쪽이 쓴 것은 되돌아가고 다음 소비자가 이어받는다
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
            consumed.append(pool.submit(consume, api, x).result(timeout=10))
        dispatch.while_locked = consume_meanwhile
        assert close(api, x) == 1 and consumed == [None]
    assert consume(api, x) is None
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

    names = ["proposal.created", "proposal.updated", "proposal.updated"]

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
    for one, other in (replies[:2], replies[2:]):  # 상태는 답한 때마다 다를 수 있지만 저장한 응답은 하나다
        assert [one[name] for name in ("call_id", "replied_at")] == [other[name] for name in ("call_id", "replied_at")]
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
        return f'{{"version":{version},"walk_limit_minutes":4}}'.encode()  # 저장된 값은 3이다. 같은 값이면 번호가 오르지 않는다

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
        assert [(e[0], e[2]) for e in events(api, call.id)] == [("proposal.created", 1), ("proposal.updated", 2)]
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
    assert [(e[0], e[2]) for c in (a, b) for e in events(api, c.id)] == [("proposal.created", 18), ("proposal.created", 1)]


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
    for call, wait_seconds in ((a, 717), (b, 699)):  # 각자 자기 일행의 값만 본다
        assert api("GET", f"/customer/dispatch-proposals/{x.id}", call.rep.token)["wait_seconds"] == wait_seconds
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
    lambda h: None, lambda h: {"outcome": "APPLIED"}, lambda h: replace(h, respond_by=None),  # 저장한 근거가 없으면 대표 마감을 짐작하지 않는다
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


@pytest.mark.parametrize("is_registered", [True, False])
def test_missing_selection_is_refused_before_anything_is_written(api, spot, dispatch, is_registered):
    """save는 None이면 새 작업을 만들어 채우므로 create를 직접 부른다. 부른 쪽이 오류를 잡고 커밋해도 남는 것이 없다."""
    from matching import proposals
    a, b, found = two_calls(api, spot)
    if is_registered:
        register(api, found)

    def everything():
        return (everything_about(api, spot, a, b), call_rows(api, a, b),
                api.sql("select count(*) from dispatch_events where call_id = any(%s)", [a.id, b.id]))
    before = everything()
    quote = proposals.Quote(solo_est=15000, pooled_est=9000, cap=10000, route_plan_id=found.route_plan_id,
                            route_plan_version=found.route_plan_version, expires_at=datetime.now(timezone.utc) + minutes(5))

    async def work(conn):
        with pytest.raises(proposals.StaleCandidate, match="작업"):
            await proposals.create(conn, found, {p.call_id: quote for p in found.parties}, "동문", found.window.start_at + timedelta(seconds=120), selected=None)
    run(api, work)
    assert dispatch.held == [] and everything() == before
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


def test_new_key_gets_the_current_result(api, pair):
    x, headers = pair(), key()
    first = reply(api, x, x.a.rep, headers=headers)
    saved = api.sql("select reply_receipt from offer_parties where proposal_id = %s and call_id = %s", x.id, x.a.id)
    assert saved == [({"version": 1, "rep_id": x.a.rep.participant, "decision": "ACCEPTED", "response": first},)]
    second = reply(api, x, x.b.rep)
    assert consume(api, x) == x.id
    before = traces(api, x)
    now = {name: second[name] for name in ("status", "is_all_accepted", "expires_at")}
    assert reply(api, x, x.a.rep) == {**first, **now} and (first["status"], now["status"]) == ("REP_PENDING", "DRIVER_PENDING")
    assert reply(api, x, x.a.rep, headers=headers) == first and traces(api, x) == before  # 같은 키에는 처음 결과를 준다


@pytest.mark.parametrize("damage", [
    "null", "'{}'", "'[]'", "reply_receipt::jsonb - 'response'", "reply_receipt::jsonb || '{\"version\": 2}'",
    "reply_receipt::jsonb || '{\"rep_id\": \"other\"}'", "reply_receipt::jsonb || '{\"decision\": \"DECLINED\"}'",
    "jsonb_set(reply_receipt::jsonb, '{response,call_id}', '\"other\"')", "jsonb_set(reply_receipt::jsonb, '{response,decision}', '\"DECLINED\"')",
    "reply_receipt::jsonb -> 'response'",
    # 파이썬에서는 True == 1 == 1.0이고 False == 0이다
    "reply_receipt::jsonb || '{\"version\": true}'", "reply_receipt::jsonb || '{\"version\": 1.0}'",
    "jsonb_set(reply_receipt::jsonb, '{response,version}', 'true')", "jsonb_set(reply_receipt::jsonb, '{response,version}', '1.0')",
    "jsonb_set(reply_receipt::jsonb, '{response,is_all_accepted}', '0')", "jsonb_set(reply_receipt::jsonb, '{response,is_all_accepted}', 'true')",
    "reply_receipt::jsonb #- '{response,close_reason}'", "jsonb_set(reply_receipt::jsonb, '{response,extra}', '1')",
    "jsonb_set(reply_receipt::jsonb, '{response,replied_at}', '\"2026-02-30T00:00:00Z\"')",
    "jsonb_set(reply_receipt::jsonb, '{response,replied_at}', '\"2026-12-28T00:00:00.5Z\"')",
    "jsonb_set(reply_receipt::jsonb, '{response,expires_at}', '\"2026-12-28T00:00:00+00:00\"')",
    "jsonb_set(reply_receipt::jsonb, '{response,expires_at}', 'null')", "jsonb_set(reply_receipt::jsonb, '{response,status}', '\"DRIVER_PENDING\"')",
    "jsonb_set(reply_receipt::jsonb, '{response,status}', '\"CLOSED\"')", "jsonb_set(reply_receipt::jsonb, '{response,close_reason}', '\"REP_REJECTED\"')"])
def test_damaged_receipt_is_not_a_success(api, pair, damage):
    """남긴 기록이 없거나 이 응답의 것이 아니면 새 키에 성공이라고 답하지 않고 제안을 한 번만 닫는다. 같은 키는 키에 남은 것을 준다."""
    x, headers = pair(), key()
    first = reply(api, x, x.a.rep, headers=headers)
    api.sql(f"update offer_parties set reply_receipt = {damage} where proposal_id = %s and call_id = %s", x.id, x.a.id)
    for decision in ("ACCEPTED", "DECLINED"):
        reply(api, x, x.a.rep, decision, 409, "PROPOSAL_ALREADY_RESPONDED")
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]
    assert closed_events(api, x.a, x.b) == [1, 1] and holds(api, x) == exclusions(api, x) == 0
    before = traces(api, x)
    assert reply(api, x, x.a.rep, headers=headers) == first and traces(api, x) == before


@pytest.mark.parametrize("path", ["proposal", "matching", "dispatch", "reply"])
def test_damaged_first_receipt_stops_the_other_party(api, pair, path):
    """첫 수락의 기록이 없으면 상대가 조회하거나 응답할 때 닫는다. 둘째 수락을 받아 넘기지 않는다."""
    x = pair()
    reply(api, x, x.a.rep)
    api.sql("update offer_parties set reply_receipt = null where proposal_id = %s and call_id = %s", x.id, x.a.id)
    if path == "reply":
        reply(api, x, x.b.rep, status=409, error="PROPOSAL_CLOSED")
    else:
        api("GET", f"/customer/dispatch-proposals/{x.id}" if path == "proposal" else f"/customer/calls/{x.b.id}/{path}", x.b.rep.token)
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x) and exclusions(api, x) == 0


def test_receipt_is_judged_by_dispatch_when_it_can(api, pair, monkeypatch):
    from dispatch import rules
    x, asked = pair(), []
    first = reply(api, x, x.a.rep)
    receipt = {"version": 1, "rep_id": x.a.rep.participant, "decision": "ACCEPTED", "response": first}
    expected = json.dumps((receipt, x.id, x.a.id, 1, x.a.rep.participant, "ACCEPTED"), sort_keys=True)

    before = traces(api, x)
    assert close(api, x) == 0 and traces(api, x) == before
    assert state(api, x) == ("REP_PENDING", None) and holds(api, x) == 1

    def is_receipt(*args):
        asked.append(json.dumps(args, sort_keys=True))
        return False

    monkeypatch.setattr(rules, "is_receipt", is_receipt)
    assert close(api, x) == 1 and details(api, x) == ["OFFER_INVALID"]
    assert asked
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and holds(api, x) == 0
    assert closed_events(api, x.a, x.b) == [1, 1]
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x) and rounds(api, x) == []

    after = traces(api, x)
    assert close(api, x) == 0 and traces(api, x) == after
    assert owners(api, x.a, x.b) == [("REQUESTED", None)] * 2
    for args in asked:
        assert args == expected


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
    assert closed_events(api, x.a, x.b) == [1, 1]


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


@pytest.mark.parametrize("reason", ["NO_DRIVER", "RECHECK_FAILED", "HOLD_EXPIRED", "HANDOFF_LOST"])
def test_closed_hand_over_tells_each_call_once(api, agreed, dispatch, reason):
    """a는 대기 한도가 지나 끝나고 b는 다시 상대를 찾는다. NO_DRIVER가 아닌 B의 사유는 RECHECK_FAILED로 닫고 상세 사유로 남긴다."""
    from core.http import utc_z
    from matching.proposals import HandoffClosed
    x, close_reason = agreed, "NO_DRIVER" if reason == "NO_DRIVER" else "RECHECK_FAILED"
    api.sql("update calls set wait_limit_at = now() - interval '1 second' where call_id = %s", x.a.id)
    start_at(api, x.a, 2, 20)
    start_at(api, x.b, 1, 40)
    old = {c.id: len(events(api, c.id)) for c in (x.a, x.b)}
    refuse_driver(dispatch, HandoffClosed(reason))
    assert consume(api, x) is None
    assert state(api, x) == ("CLOSED", close_reason) and details(api, x) == [reason]
    assert rounds(api, x) == [] and holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0
    assert owners(api, x.a, x.b) == [("UNMATCHED", None), ("REQUESTED", None)] and numbers(api, x.a, x.b) == [(2, 22), (1, 41)]

    def new_events(call):
        return [(e[0], e[2], e[3]) for e in events(api, call.id)[old[call.id]:]]

    assert new_events(x.a)[0][:2] == ("call.unmatched", 21)
    if reason == "NO_DRIVER":
        expires_at = utc_z(api.sql("select expires_at from proposals where proposal_id = %s", x.id)[0][0])
        for call, state_version, offset in ((x.a, 22, 1), (x.b, 41, 0)):
            payload = {"call_id": call.id, "proposal_id": x.id, "status": "CLOSED", "expires_at": expires_at, "close_reason": "NO_DRIVER"}
            assert new_events(call)[offset:] == [("proposal.updated", state_version, payload)]
    else:
        limit = utc_z(api.sql("select wait_limit_at from calls where call_id = %s", x.a.id)[0][0])

        def failed(status, wait_limit_at):
            return {"proposal_id": x.id, "close_reason": close_reason, "call_status": status, "wait_limit_at": wait_limit_at}

        assert new_events(x.a)[1:] == [("dispatch.failed", 22, failed("UNMATCHED", limit))]
        assert new_events(x.b) == [("dispatch.failed", 41, failed("REQUESTED", None))]
    before = traces(api, x)
    assert consume(api, x) is None and close(api, x) == 0 and traces(api, x) == before


@pytest.mark.parametrize("case", ["event", "release", "reason"])
def test_closed_hand_over_rolls_back_as_a_whole(api, agreed, dispatch, monkeypatch, case):
    from matching.proposals import HandoffClosed
    x, before = agreed, (traces(api, agreed), owners(api, agreed.a, agreed.b))
    refuse_driver(dispatch, HandoffClosed("REP_TIMEOUT" if case == "reason" else "NO_DRIVER"))  # B가 대표 탓으로 닫을 수는 없다
    dispatch.is_broken = case == "release"
    with monkeypatch.context() as patch:
        if case == "event":
            written = fail_event(patch, 2)
        with pytest.raises(HandoffClosed if case == "reason" else RuntimeError):
            consume(api, x)
    if case == "event":
        assert sorted(has_event for _, _, has_event in written.values()) == [False, True]
    assert (traces(api, x), owners(api, x.a, x.b)) == before and rounds(api, x) == [] and unfinished(api, x) == 1
    dispatch.is_broken = False
    refuse_driver(dispatch, HandoffClosed("NO_DRIVER"))
    assert consume(api, x) is None and state(api, x) == ("CLOSED", "NO_DRIVER") and unfinished(api, x) == 0
    assert closed_events(api, x.a, x.b) == [1, 1]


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
    assert [(e[0], e[3]["status"]) for e in events(api, x.b.id)[count_b:]] == [("proposal.updated", "CLOSED")]


def test_solo_proposal_is_left_to_dispatch(api, spot):
    call = pool_call(api, spot)
    api.sql("update calls set mode = 'SOLO' where call_id = %s", call.id)
    y = make_proposal(api, call, status="DRIVER_PENDING", left=-1)
    before = call_rows(api, call), state(api, y), kinds(api, y), events(api, call.id)
    assert close(api, y) == 0 and consume(api, y) is None
    assert api("GET", f"/customer/calls/{call.id}/dispatch", call.rep.token)["dispatch_status"] == "WAITING_DRIVER"
    assert (call_rows(api, call), state(api, y), kinds(api, y), events(api, call.id)) == before


def test_competing_consumers_request_a_driver_once(api, agreed):
    x = agreed
    with ThreadPoolExecutor(3) as pool:
        done = [asked.result(timeout=20) for asked in [pool.submit(consume, api, x) for _ in range(3)]]
    assert done.count(x.id) == 1 and done.count(None) == 2  # 잠금을 처음 얻은 쪽만 넘긴다
    assert rounds(api, x) == [(1, 1)] and unfinished(api, x) == 0


@pytest.mark.parametrize("held", [
    "select pg_advisory_xact_lock(2, 1) where %s <> ''",
    "select 1 from proposals where proposal_id = %s for update", "select 1 from offer_parties where proposal_id = %s for update",
    *(f"select 1 from {table} where call_id = (select max(call_id) from offer_parties where proposal_id = %s) for update" for table in ("calls", "call_conditions")),
    *(f"select 1 from {table} where party_id = (select max(party_id) from calls join offer_parties using (call_id) where proposal_id = %s) for update"
      for table in ("parties", "party_members")),
    "select 1 from members where member_id = (select max(member_id) from party_members join calls using (party_id) join offer_parties using (call_id)"
    " where proposal_id = %s) for update"])
def test_hand_over_does_not_wait_for_any_lock(api, agreed, dispatch, held):
    """남이 하나라도 쥐고 있으면 기다리지 않고, 일부만 잠근 채로 무엇도 바꾸지 않는다."""
    x, before = agreed, traces(api, agreed)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(held, (x.id,))
        with ThreadPoolExecutor(1) as pool:
            asked = pool.submit(consume, api, x)
            try:
                assert asked.result(timeout=5) is None
            finally:
                other.rollback()
    assert traces(api, x) == before and unfinished(api, x) == 1 and rounds(api, x) == dispatch.supplies == []
    assert consume(api, x) == x.id and rounds(api, x) == [(1, 1)]


def test_cancel_wins_over_the_consumers(api, agreed):
    """취소하는 쪽이 배차 잠금을 쥔 동안에는 넘기지 않고, 끝난 뒤에는 취소로 닫는다."""
    x = agreed
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as holder:
        holder.execute("select pg_advisory_xact_lock(2, 1)")
        cancel(SimpleNamespace(sql=lambda query, *values: holder.execute(query, values)), x.a)
        assert consume(api, x) is None and unfinished(api, x) == 1
    assert consume(api, x) is None and consume(api, x) is None
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and rounds(api, x) == [] and holds(api, x) == unfinished(api, x) == 0
    assert closed_events(api, x.a, x.b) == [1, 1]


@pytest.mark.parametrize("is_close_first", [True, False])
def test_expiry_and_hand_over_close_once(api, agreed, is_close_first):
    x, passed = agreed, []
    expire(api, x)
    if is_close_first:  # 정리는 잠금을 기다리고, 그동안 온 소비자는 그냥 지나간다
        assert queue(api, lambda: close(api, x), meanwhile=lambda holder: passed.append(consume(api, x))) == [1]
        assert passed == [None] and consume(api, x) is None
    else:
        assert consume(api, x) is None and close(api, x) == 0
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["DEADLINE_PASSED"] and rounds(api, x) == []
    assert closed_events(api, x.a, x.b) == [1, 1]


def test_waiting_duplicate_replies_get_one_receipt(api, pair):
    x = pair()
    first, second = queue(api, *[lambda: reply(api, x, x.a.rep)] * 2)
    assert first == second and kinds(api, x).count("REP_ACCEPTED") == 1
    assert [e[0] for e in events(api, x.a.id)] == ["proposal.created", "proposal.updated"]


# 아래는 칸을 먼저 잃은 제안, 호출을 쥔 근거가 없는 옛 제안, 확보 시각


def closed_events(api, *calls):
    """호출마다 제안이 닫혔다고 알린 횟수."""
    return [[(e[0], e[3].get("status")) for e in events(api, c.id)].count(("proposal.updated", "CLOSED")) for c in calls]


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


def lose_hold(dispatch, monkeypatch, answer=False):
    """칸 예약은 그대로 둔 채 B가 점유를 잃었다고(answer가 True면 살아 있다고) 답하게 한다. 물어본 제안을 차례로 준다."""
    asked = []

    async def is_held(conn, proposal_id):
        asked.append(proposal_id)
        return answer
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


def due(api):
    """제안을 지정하지 않은 정리가 고르는 것. 한 번 쓰고 닫는 이 연결에서만 JIT를 끈다. 켜 두면 실행보다 컴파일이 오래 걸린다."""
    from matching import repository

    async def work(conn):
        await conn.execute("set local jit = off")
        return await repository.ended_proposals(conn, None, None, 100000)
    return run(api, work)


def test_only_a_permitted_request_asks_about_a_live_proposal(api, pair, dispatch, monkeypatch):
    from matching import proposals
    x, other = pair(), person(api, "customer")
    asked, before = lose_hold(dispatch, monkeypatch), traces(api, x)
    api("GET", f"/customer/dispatch-proposals/{x.id}", other.token, 404, "PROPOSAL_NOT_FOUND")
    for path in ("matching", "dispatch"):
        api("GET", f"/customer/calls/{x.a.id}/{path}", other.token, 403, "NOT_CALL_MEMBER")
    assert x.id not in due(api)  # 제안을 지정하지 않은 정리는 멀쩡한 제안을 잠그지 않는다
    proposals.connect_dispatch(None)  # B가 없으면 묻지 못하므로 전처럼 그대로 보여 준다
    assert shown(api, x, x.a) == [1, 1, 1] and close(api, x) == 0
    assert asked == [] and traces(api, x) == before
    proposals.connect_dispatch(dispatch)
    assert close(api, x) == 1 and asked == [x.id] and details(api, x) == ["HOLD_LOST"]  # 지정하면 멀쩡해 보여도 묻는다


@pytest.mark.parametrize("path", ["proposal", "matching", "dispatch", "sweep", "reply"])
def test_lost_hold_is_closed_before_the_hand_over(api, agreed, dispatch, monkeypatch, path):
    """전원이 동의한 뒤에도 넘기기 전이면, 마감 전이라도 잃은 점유를 한 번만 닫는다."""
    x = agreed
    asked = lose_hold(dispatch, monkeypatch)
    assert seconds_left(api, x) > 0
    if path == "sweep":
        assert (close(api, x), close(api, x)) == (1, 0)
    elif path == "reply":
        assert reply(api, x, x.a.rep)["status"] == "CLOSED"  # 내 결정은 그대로고 상태는 지금 것이다
    else:
        api("GET", f"/customer/dispatch-proposals/{x.id}" if path == "proposal" else f"/customer/calls/{x.b.id}/{path}", x.b.rep.token)
    assert asked == [x.id] and state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]
    assert consume(api, x) is None and rounds(api, x) == []


def test_handed_over_proposal_is_not_asked_about(api, agreed, dispatch, monkeypatch):
    x = agreed
    assert consume(api, x) == x.id
    asked, before = lose_hold(dispatch, monkeypatch), traces(api, x)
    api.sql("delete from reservations where proposal_id = %s", x.id)
    shown(api, x, x.a)
    assert close(api, x) == 0 and x.id not in due(api) and asked == []
    assert state(api, x) == ("DRIVER_PENDING", None) and events(api, x.a.id, x.b.id) == before[3]


@pytest.mark.parametrize("accepted", [0, 1, 2])
@pytest.mark.parametrize("damage", ["RESERVATION", "SHORTENED", "OFFER", "CANCELED"])
def test_sweep_picks_only_what_needs_care(api, pair, accepted, damage):
    x = pair()
    for call in (x.a, x.b)[:accepted]:
        reply(api, x, call.rep)
    assert x.id not in due(api)
    if damage == "RESERVATION":
        api.sql("delete from reservations where proposal_id = %s", x.id)
    elif damage == "SHORTENED":
        api.sql("update reservations set expires_at = now() + interval '20 seconds' where proposal_id = %s", x.id)
    elif damage == "OFFER":
        lose_offer(api, x)
    else:
        cancel(api, x.a)
    assert x.id in due(api)
    is_short = damage == "SHORTENED"  # 마감만 앞당겨졌으면 닫지 않고 제안의 마감을 줄인다
    assert close(api, x) == (0 if is_short else 1) and x.id not in due(api)
    assert (0 < seconds_left(api, x) <= 20) if is_short else holds(api, x) == 0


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


# 아래는 B에 묻기 전의 보호, 확보한 회원, 조건 변경과 매칭 작업


@pytest.mark.parametrize("case, detail", [("LOST", "OFFER_INVALID"), ("LOST_AND_CANCELED", "CALL_CANCELED"), ("CANCELED", "CALL_CANCELED"),
                                          ("MOVED", "OFFER_INVALID")])
@pytest.mark.parametrize("is_agreed", [False, True])
def test_broken_pool_is_closed_without_asking_dispatch(api, pair, dispatch, monkeypatch, is_agreed, case, detail):
    """B의 is_held는 두 일행의 줄이 다 있다고 보고 읽어, 한 줄이 없으면 KeyError를 낸다. 그 전에 사유를 정해 남은 것만 푼다."""
    x = pair()
    if is_agreed:
        reply(api, x, x.a.rep)
        reply(api, x, x.b.rep)
    if case.startswith("LOST"):
        lose_offer(api, x)
    if case.endswith("CANCELED"):
        cancel(api, x.a)
    y = make_proposal(api, x.b) if case == "MOVED" else None

    async def is_held(conn, proposal_id):
        raise KeyError(proposal_id)
    monkeypatch.setattr(dispatch, "is_held", is_held)
    if is_agreed:
        assert consume(api, x) is None and rounds(api, x) == [] and unfinished(api, x) == 0
    else:
        assert close(api, x) == 1
    assert details(api, x) == [detail] and holds(api, x) == exclusions(api, x) == 0
    assert owners(api, x.b) == ([("PROVISIONAL", y.id)] if y else [("REQUESTED", None)])


def save_context(api, spot, x):
    """B가 확보하며 남기는 기록. 자리마다 어느 회원이었는지가 들어 있다."""
    now, job, quote = datetime.now(timezone.utc), f"job_{uuid.uuid4().hex}", f"quote_{uuid.uuid4().hex}"
    add(api, "dispatch_jobs", job_id=job, request_body="{}")
    add(api, "dispatch_quotes", quote_request_id=f"qr_{uuid.uuid4().hex}", job_id=job, candidate_id=x.found.candidate_id, basis="{}", requested_at=now,
        quote_id=quote, quote_body="{}", received_at=now)
    calls = {c.id: {"members": {p.participant: p.id for p in c.people}, "walk_seconds": 0} for c in (x.a, x.b)}
    add(api, "dispatch_context", proposal_id=x.id, job_id=job, candidate_id=x.found.candidate_id, zone_id=spot.zone, held_at=now,
        rep_by=now + timedelta(seconds=45), secure_by=now + minutes(5), quote_id=quote, quote_until=now + minutes(5), snapshot=json.dumps({"calls": calls}))


def test_member_who_took_over_the_seat_cannot_reply(api, pair, spot):
    """대표 자리의 참여자는 그대로인데 회원이 바뀌었다. 제안을 받은 사람이 아니므로 응답할 수 없고 제안은 닫는다."""
    x, other = pair(), person(api, "customer")
    save_context(api, spot, x)
    assert api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)["is_response_required"] is True
    api.sql("update party_members set member_id = %s where participant_id = %s", other.id, x.a.rep.participant)
    before = traces(api, x)
    reply(api, x, other, status=403, error="NOT_REPRESENTATIVE")
    reply(api, x, x.a.rep, status=404, error="PROPOSAL_NOT_FOUND")
    assert traces(api, x) == before
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]


def ownership(api, *calls):
    return [api.sql("select dispatch_job_id, dispatch_generation, version, state_version from calls where call_id = %s", c.id)[0] for c in calls]


@pytest.mark.parametrize("is_answered", [False, True])
@pytest.mark.parametrize("changes", [{"walk_limit_minutes": 4}, {"wait_limit_minutes": 40}])
def test_changed_preferences_leave_the_matching_job(api, spot, changes, is_answered):
    """답을 기다리는 작업이면 동료도 풀어 준다. 답을 받은 작업의 동료와 다른 작업의 호출은 그대로다."""
    a, b, found = two_calls(api, spot)
    job, apart = register(api, found).job_id, pool_call(api, spot)
    other_job = f"job_{uuid.uuid4().hex}"
    add(api, "dispatch_jobs", job_id=other_job, request_body="{}")
    api.sql("update calls set dispatch_job_id = %s where call_id = %s", other_job, apart.id)
    if is_answered:
        api.sql("update dispatch_jobs set result_body = '{}', selection_body = '{}', received_at = clock_timestamp() where job_id = %s", job)
    (_, one, *_), (_, two, *_), untouched = before = ownership(api, a, b, apart)
    assert edit(api, a, 0, **changes)["state_version"] == 1
    assert ownership(api, a, b, apart) == [(None, one + 1, 2, 1), before[1] if is_answered else (None, two + 1, 1, 0), untouched]
    assert [e[0] for e in events(api, a.id)] == ["matching.updated"] and events(api, b.id, apart.id) == []


def test_unchanged_preferences_keep_the_matching_job(api, spot):
    a, b, found = two_calls(api, spot)
    register(api, found)
    before = ownership(api, a, b), call_rows(api, a, b)
    same = {"walk_limit_minutes": 5, "wait_limit_minutes": 30, "detour_limit_minutes": 10, "max_size": 3, "gender_rule": "SAME_GENDER"}
    seen = edit(api, a, 0, **same)
    assert seen["state_version"] == 0 and seen["preferences"] == {"taxi_type": "MEDIUM", **same}
    assert (ownership(api, a, b), call_rows(api, a, b)) == before and events(api, a.id, b.id) == []
    assert api.sql("select count(*) from call_events where call_id = %s", a.id) == [(0,)]


@pytest.mark.parametrize("held", ["select pg_advisory_xact_lock(2, 1) where %s <> ''", "select 1 from calls where call_id = %s for update"])
def test_preferences_are_refused_without_waiting_for_a_lock(api, spot, held):
    """남이 배차 공통 잠금이나 동료의 호출을 쥐고 있어도, 바꿀 수 없는 사람은 기다리지 않고 거절된다."""
    from matching import repository
    a, b, found = two_calls(api, spot, 2)
    register(api, found)
    assert run(api, lambda conn: repository.read_peers(conn, a.id)) == [b.id]
    asks = [(a, a.people[1], 403, "NOT_REPRESENTATIVE"), (a, person(api, "customer"), 403, "NOT_CALL_MEMBER"),
            (SimpleNamespace(id="call_none"), a.rep, 404, "CALL_NOT_FOUND")]
    before = stored(api, a), stored(api, b)
    with ThreadPoolExecutor(len(asks)) as pool, psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(held, (b.id,))
        asked = [pool.submit(edit, api, call, 0, status, error, who=who, walk_limit_minutes=3) for call, who, status, error in asks]
        try:
            for one in asked:
                one.result(timeout=5)
        finally:
            other.rollback()
    assert (stored(api, a), stored(api, b)) == before and [saved_keys(api, who) for _, who, *_ in asks] == [0, 0, 0]


def test_preferences_check_the_representative_again_after_the_lock(api, spot):
    """처음에는 대표였지만 배차 잠금을 기다리는 사이 바뀌었다. 정리할 제안이 없어 조건 변경의 잠금에서 기다린다."""
    a, b, found = two_calls(api, spot, 2)
    register(api, found)
    before = stored(api, a), stored(api, b)
    queue(api, lambda: edit(api, a, 0, 403, "NOT_REPRESENTATIVE", walk_limit_minutes=3), meanwhile=lambda holder: change_representative(holder, a))
    assert (stored(api, a), stored(api, b)) == before and saved_keys(api, a.rep) == 0
    assert edit(api, a, 0, who=a.people[1], walk_limit_minutes=3)["state_version"] == 1


def test_saved_preferences_key_comes_before_the_permission(api, spot):
    """대표가 바뀐 뒤에도 같은 키에는 처음 결과를 주고, 내용이 다르면 권한보다 먼저 키로 거절한다."""
    call, headers = pool_call(api, spot, 2), key()
    first = edit(api, call, 0, headers=headers, walk_limit_minutes=3)
    change_representative(api, call)
    before = stored(api, call)
    assert edit(api, call, 0, headers=headers, walk_limit_minutes=3) == first
    edit(api, call, 0, 409, "IDEMPOTENCY_KEY_REUSED", headers=headers, walk_limit_minutes=4)
    edit(api, call, 1, 403, "NOT_REPRESENTATIVE", walk_limit_minutes=4)
    assert stored(api, call) == before and saved_keys(api, call.rep) == 1


def test_two_representatives_cannot_change_preferences(api, spot):
    """대표가 둘이면 배차 잠금을 기다리지 않고 둘 다 거절한다. 조회와 저장한 키의 결과는 그대로고, 다시 하나가 되면 바꿀 수 있다."""
    call, headers = pool_call(api, spot, 2), key()
    first = edit(api, call, 0, headers=headers, walk_limit_minutes=3)
    add_representative(api, call)
    before = stored(api, call)
    with ThreadPoolExecutor(2) as pool, psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute("select pg_advisory_xact_lock(2, 1)")
        asked = [pool.submit(edit, api, call, 1, 403, "NOT_REPRESENTATIVE", who=who, walk_limit_minutes=4) for who in call.people]
        try:
            for one in asked:
                one.result(timeout=5)
        finally:
            other.rollback()
    for who in call.people:
        assert api("GET", f"/customer/calls/{call.id}/matching", who.token)["is_representative"] is True
        assert api("GET", f"/customer/calls/{call.id}/dispatch", who.token)["dispatch_status"] == "SEARCHING"
    assert edit(api, call, 0, headers=headers, walk_limit_minutes=3) == first
    edit(api, call, 0, 409, "IDEMPOTENCY_KEY_REUSED", headers=headers, walk_limit_minutes=4)
    assert stored(api, call) == before and [saved_keys(api, who) for who in call.people] == [1, 0]

    change_representative(api, call)
    edit(api, call, 1, 403, "NOT_REPRESENTATIVE", walk_limit_minutes=4)
    assert edit(api, call, 1, who=call.people[1], walk_limit_minutes=4)["state_version"] == 2


def test_preferences_are_refused_when_a_second_representative_appears_while_waiting(api, spot):
    """요청할 때는 하나뿐인 대표였지만 배차 잠금을 기다리는 사이 대표가 늘었다. 함께 풀 동료도 건드리지 않는다."""
    a, b, found = two_calls(api, spot, 2)
    register(api, found)
    before = stored(api, a), stored(api, b)
    queue(api, lambda: edit(api, a, 0, 403, "NOT_REPRESENTATIVE", walk_limit_minutes=3), meanwhile=lambda holder: add_representative(holder, a))
    assert api.sql("select count(*) from party_members where participant_id = any(%s) and role = 'REPRESENTATIVE'", [p.participant for p in a.people]) == [(2,)]
    assert (stored(api, a), stored(api, b)) == before and [saved_keys(api, who) for who in a.people] == [0, 0]


@pytest.mark.parametrize("is_waiting", [False, True])
def test_two_representatives_do_not_close_the_ended_proposal_by_editing(api, pair, is_waiting):
    """조건 변경에 앞선 만료 정리도 하나뿐인 대표만 할 수 있다. 정리의 잠금을 기다리는 사이 대표가 늘어도 같다. 조회로는 전처럼 정리한다."""
    x = pair(size=2)
    expire(api, x)
    before = traces(api, x), stored(api, x.a), stored(api, x.b)

    def ask(who):
        edit(api, x.a, 1, 403, "NOT_REPRESENTATIVE", who=who, walk_limit_minutes=3)
    if is_waiting:
        queue(api, lambda: ask(x.a.rep), meanwhile=lambda holder: add_representative(holder, x.a))
    else:
        add_representative(api, x.a)
        ask(x.a.rep)
    ask(x.a.people[1])
    assert (traces(api, x), stored(api, x.a), stored(api, x.b)) == before and [saved_keys(api, who) for who in x.a.people] == [0, 0]
    assert api("GET", f"/customer/calls/{x.a.id}/matching", x.a.people[1].token)["matching_status"] == "SEARCHING"
    assert state(api, x) == ("CLOSED", "REP_TIMEOUT") and holds(api, x) == 0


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


# 아래는 실제 배차와 같은 모양의 연결: 저장한 작업과 확보 근거에 대조하고, 앞당겨진 마감과 걸어갈 시간을 지킨다


@dataclass(frozen=True)
class Selected:
    job_id: str
    candidate_id: str
    quote_request_id: str
    quote_id: str
    supply: dict


class RealDispatch(FakeDispatch):
    """확보 근거를 dispatch_context에 남기고 두 시각만 준다. 앞당겨진 한도를 is_held에서 저장하며, 기사 요청은 아직 만들지 않았다."""
    damage = None  # 남길 근거를 바꾸거나(None을 주면) 남기지 않는다
    is_strict = False  # 풀 때도 실제 배차처럼 근거를 읽는다. 근거가 없으면 아무것도 풀지 않고, 필요한 칸이 없으면 오류를 낸다
    requested = 0

    async def hold(self, conn, proposal_id, candidate, pickup_at, *, selected):
        from matching.proposals import Hold
        held = await super().hold(conn, proposal_id, candidate, pickup_at, selected=selected)
        saved = {"held_at": held.held_at, "rep_by": held.respond_by, "calls": {p.call_id: {"walk_seconds": p.walk_seconds, "members": {}} for p in candidate.parties}}
        cur = await conn.execute("select c.call_id, m.participant_id, m.member_id from calls c join party_members m using (party_id) where c.call_id = any(%s)",
                                 (list(saved["calls"]),))
        for call_id, participant, member in await cur.fetchall():
            saved["calls"][call_id]["members"][participant] = member
        if self.damage:
            saved = self.damage(saved)
        if saved:
            cur = await conn.execute("select zone_id from dispatch_pickup_policy where pickup_point_id = %s", (candidate.pickup_point_id,))
            zone, = await cur.fetchone()
            await conn.execute(
                "insert into dispatch_context (proposal_id, job_id, candidate_id, zone_id, held_at, rep_by, secure_by, quote_id, quote_until, snapshot)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (proposal_id, selected.job_id, selected.candidate_id, zone, saved["held_at"], saved["rep_by"], pickup_at, selected.quote_id,
                 held.held_at + minutes(4), json.dumps({"calls": saved["calls"]})))
        return Hold(held.held_at, held.hold_expires_at)

    async def is_held(self, conn, proposal_id):
        await conn.execute(  # 확보한 시각보다 이르게는 줄이지 않는다
            "update reservations set expires_at = least(expires_at, (select greatest(min(c.wait_limit_at), min(x.held_at) + interval '1 microsecond')"
            " from offer_parties o join calls c using (call_id) left join dispatch_context x on x.proposal_id = o.proposal_id"
            " where o.proposal_id = %s having min(c.wait_limit_at) is not null)) where proposal_id = %s and status = 'HELD'", (proposal_id, proposal_id))
        await conn.execute(
            "update dispatch_context set rep_by = least(rep_by, (select r.expires_at from reservations r where r.proposal_id = %s and r.status = 'HELD'))"
            " where proposal_id = %s and exists (select 1 from proposals p where p.proposal_id = %s and p.status = 'REP_PENDING')", (proposal_id,) * 3)
        return await super().is_held(conn, proposal_id)

    async def release(self, conn, proposal_id, reason):
        if self.is_strict:
            cur = await conn.execute("select snapshot from dispatch_context where proposal_id = %s", (proposal_id,))
            found = await cur.fetchone()
            if not found:
                return
            for name in ("route_plan", "bay_id"):  # 값이 null인 것은 괜찮다
                if name not in found[0]:
                    raise KeyError(name)
        await super().release(conn, proposal_id, reason)

    async def request_driver(self, conn, proposal_id, version):
        self.requested += 1
        raise NotImplementedError


@pytest.fixture
def port(dispatch):
    from matching import proposals
    real = RealDispatch()
    proposals.connect_dispatch(real)
    return real


def select(api, found, a, b, damage=None):
    """B가 저장하는 작업, 결과, 견적을 남기고 B가 바꾼 후보와 선택을 준다. damage는 저장하기 전의 (요청, 결과)를 고친다."""
    from core.http import utc_z
    job, quote, asked = (f"{name}_{uuid.uuid4().hex}" for name in ("job", "quote", "qr"))
    now, walks, detours = datetime.now(timezone.utc), {p.call_id: p.walk_seconds for p in found.parties}, {p.call_id: p.detour_seconds for p in found.parties}
    request, drops, call_of = {"calls": [], "party_snapshots": []}, {}, {}
    for call in (a, b):
        (party, version, route_version, requested_at, wait_limit_at), = api.sql(
            "select c.party_id, c.version, y.route_version, c.requested_at, coalesce(c.wait_limit_at, c.requested_at + make_interval(mins => k.wait_limit))"
            " from calls c join parties y using (party_id) join call_conditions k using (call_id) where c.call_id = %s", call.id)
        people = api.sql("select participant_id, invite_seq, st_y(dropoff::geometry), st_x(dropoff::geometry) from party_members where party_id = %s"
                         " order by invite_seq desc", party)  # 배열의 순서는 초대 순서와 다르다
        drops |= {who: f"{lat:.6f},{lng:.6f}" for who, _, lat, lng in people}
        call_of |= {who: call.id for who, *_ in people}
        request["calls"].append({"call_id": call.id, "party_id": party, "version": version, "party_route_version": route_version,
                                 "requested_at": utc_z(requested_at), "wait_limit_at": utc_z(wait_limit_at),
                                 "pickup_candidates": [{"pickup_point_id": found.pickup_point_id, "walk_seconds": walks[call.id]}]})
        request["party_snapshots"].append({
            "party_id": party, "rep_id": call.rep.participant, "route_version": route_version,
            "participants": [{"participant_id": who, "invite_seq": seq, "eligible": True, "pool_consent": True, "matching_group": "G1",
                              "dropoff_id": drops[who]} for who, seq, *_ in people]})
    stops = [{"stop_id": s.point_id, "alight": [who for who, drop in drops.items() if drop == s.point_id]} for s in found.stops]
    times = [{"participant_id": who, "detour_seconds": detours[call_id]} for who, call_id in call_of.items()]
    result = {"candidates": [{"candidate_id": found.candidate_id, "route_plan": {"stops": stops, "passenger_times": times}}]}
    if damage:
        damage(request, result)
    add(api, "dispatch_jobs", job_id=job, request_body=json.dumps(request), result_body=json.dumps(result), selection_body="{}", received_at=now)
    add(api, "dispatch_quotes", quote_request_id=asked, job_id=job, candidate_id=found.candidate_id, basis="{}", requested_at=now, quote_id=quote,
        quote_body="{}", received_at=now)
    api.sql("update calls set dispatch_job_id = %s, dispatch_generation = dispatch_generation + 1 where call_id = any(%s)", job, [a.id, b.id])
    group = {"matching_group": "MEDIUM:G1"}
    candidate = found.model_copy(update={
        **group, "parties": tuple(p.model_copy(update=group) for p in found.parties),
        "stops": tuple(s.model_copy(update={"call_ids": tuple(sorted(s.call_ids))}) for s in found.stops)})
    return candidate, Selected(job, found.candidate_id, asked, quote, SUPPLY)


def real_calls(api, spot):
    """a의 두 사람은 서로 다른 곳에 내린다."""
    a, b = pool_call(api, spot, 2), pool_call(api, spot, east=0.06)
    api.sql("update party_members set dropoff = %s where participant_id = %s", f"SRID=4326;POINT(127.07 {spot.lat})", a.people[1].participant)
    found, = find(api, a, b)
    return a, b, found


@pytest.fixture
def real(api, spot, port):
    def go(accepted=0, later=120):
        a, b, found = real_calls(api, spot)
        candidate, selected = select(api, found, a, b)
        x = SimpleNamespace(a=a, b=b, found=candidate, selected=selected, id=save(api, candidate, later, selected=selected))
        for call in (a, b)[:accepted]:
            reply(api, x, call.rep)
        return x
    return go


def hand_over(api, x):
    """실제 배차는 supply를 받지 않는다."""
    from matching import proposals
    return run(api, lambda conn: proposals.consume_next(conn, x.id))


def plan_of(api, x):
    return api.sql("select route_plan from proposals where proposal_id = %s", x.id)[0][0]


def deadlines(api, x):
    return api.sql("select p.expires_at, r.expires_at from proposals p join reservations r using (proposal_id) where proposal_id = %s", x.id)[0]


def limit(api, call, seconds):
    return api.sql("update calls set wait_limit_at = clock_timestamp() + make_interval(secs => %s) where call_id = %s returning wait_limit_at",
                   seconds, call.id)[0][0]


def set_walk(api, x, value):
    api.sql("update dispatch_context set snapshot = jsonb_set(snapshot::jsonb, array['calls', %s, 'walk_seconds'], %s::jsonb) where proposal_id = %s",
            x.b.id, value, x.id)


def test_open_calls_leave_out_repeats_and_kept_pairs(api, monkeypatch):
    from dispatch import search
    from matching import repository

    async def waiting_groups(conn, job_id=None):
        return {"open": ["a", "b", "a", "c"], "kept": [("b", "d")]}
    monkeypatch.setattr(search, "waiting_groups", waiting_groups, raising=False)
    assert run(api, repository.open_calls) == ["a", "c"]


def test_recorded_selection_is_proposed_and_waits_for_a_driver(api, port, real):
    x = real()
    asked, = port.held
    assert asked.candidate is x.found and asked.selected is x.selected
    plan = plan_of(api, x)
    held_at, respond_by, until = (datetime.fromisoformat(plan[name]) for name in ("held_at", "respond_by", "total_expires_at"))
    assert (respond_by - held_at, until - held_at) == (timedelta(seconds=45), timedelta(seconds=90))
    assert deadlines(api, x) == (respond_by, until) and plan["deadline_reason"] == "REP_TIMEOUT"
    for call in (x.a, x.b):
        assert x.id not in due(api)
        reply(api, x, call.rep)
    assert x.id not in due(api) and deadlines(api, x) == (until, until)

    before = traces(api, x)
    with pytest.raises(NotImplementedError):
        hand_over(api, x)
    assert port.requested == 1 and traces(api, x) == before and holds(api, x) == unfinished(api, x) == 1
    with pytest.raises(TypeError):  # supply를 모르는 포트에 supply를 빼고 다시 부르지 않는다
        consume(api, x)
    assert port.requested == 1 and traces(api, x) == before and unfinished(api, x) == 1


def swap_dropoffs(request, result):
    one, other = request["party_snapshots"][0]["participants"]
    one["dropoff_id"], other["dropoff_id"] = other["dropoff_id"], one["dropoff_id"]


@pytest.mark.parametrize("damage", [
    lambda q, r: q.clear(), lambda q, r: r.clear(), lambda q, r: r.update(candidates=[]), lambda q, r: q.pop("party_snapshots"),
    lambda q, r: q["calls"][0].update(version=9), lambda q, r: q["calls"][0].update(party_route_version=9),
    lambda q, r: q["calls"][1].update(pickup_candidates=[]), lambda q, r: q["calls"][1]["pickup_candidates"][0].update(walk_seconds=301),
    lambda q, r: q["party_snapshots"][0].update(route_version=9), lambda q, r: q["party_snapshots"][0].update(rep_id="other"),
    lambda q, r: q["party_snapshots"][0]["participants"].pop(), lambda q, r: q["party_snapshots"][0]["participants"][0].update(eligible=False),
    lambda q, r: q["party_snapshots"][0]["participants"][0].update(pool_consent=False),
    lambda q, r: q["party_snapshots"][1]["participants"][0].update(matching_group="G2"), swap_dropoffs,
    lambda q, r: r["candidates"][0]["route_plan"]["stops"][0]["alight"].clear(),
    lambda q, r: r["candidates"][0]["route_plan"]["stops"][1]["alight"].extend(r["candidates"][0]["route_plan"]["stops"][0]["alight"]),
    lambda q, r: r["candidates"][0]["route_plan"]["passenger_times"][0].update(detour_seconds=601)])
def test_selection_that_does_not_match_the_calls_is_not_proposed(api, spot, port, damage):
    """저장한 작업이 없거나 지금 DB와 다르면, 지금 값으로 대신하지 않고 확보하기 전에 멈춘다."""
    from matching.proposals import StaleCandidate
    a, b, found = real_calls(api, spot)
    candidate, selected = select(api, found, a, b, damage)
    before = everything_about(api, spot, a, b)
    with pytest.raises(StaleCandidate):
        save(api, candidate, selected=selected)
    assert port.held == [] and everything_about(api, spot, a, b) == before


@pytest.mark.parametrize("is_closed", [True, False])
def test_recorded_selection_needs_an_open_point_both_can_reach(api, spot, port, is_closed):
    """저장한 작업이 온전해도, 그사이 구역이 닫혔거나 한 일행이 걸어갈 수 없게 됐으면 확보하기 전에 멈춘다."""
    from matching.proposals import StaleCandidate
    a, b, found = real_calls(api, spot)
    candidate, selected = select(api, found, a, b)
    if is_closed:
        api.sql("update zones set status = 'CLOSED' where zone_id = %s", spot.zone)
    else:  # 약 1.1km 떨어져 도보 5분을 넘는다
        api.sql("update calls set origin = %s where call_id = %s", f"SRID=4326;POINT(127 {spot.lat + 0.01})", b.id)
    before = everything_about(api, spot, a, b)
    with pytest.raises(StaleCandidate, match="승차 지점"):
        save(api, candidate, selected=selected)
    assert port.held == [] and everything_about(api, spot, a, b) == before


@pytest.mark.parametrize("change", [
    lambda c: {"matching_group": "MEDIUM:FEMALE"}, lambda c: {"candidate_id": "other"}, lambda c: {"headcount": 2}, lambda c: {"stops": c.stops[::-1]},
    lambda c: {"stops": (c.stops[0].model_copy(update={"call_ids": c.stops[1].call_ids}), *c.stops[1:])},
    lambda c: {"parties": (c.parties[0].model_copy(update={"matching_group": "MEDIUM:G2"}), c.parties[1])}])
def test_candidate_that_differs_from_the_saved_route_is_not_proposed(api, spot, port, change):
    from matching.proposals import StaleCandidate
    a, b, found = real_calls(api, spot)
    candidate, selected = select(api, found, a, b)
    before = everything_about(api, spot, a, b)
    with pytest.raises(StaleCandidate):
        save(api, candidate.model_copy(update=change(candidate)), selected=selected)
    assert port.held == [] and everything_about(api, spot, a, b) == before


@pytest.mark.parametrize("change", [
    lambda c: {"distance_meters": c.distance_meters + 1},
    lambda c: {"stops": (c.stops[0].model_copy(update={"arrival_seconds": c.stops[0].arrival_seconds + 1}), *c.stops[1:])},
    lambda c: {"parties": (c.parties[0].model_copy(update={"detour_seconds": 9999}), c.parties[1])}])
def test_changed_numbers_are_left_to_dispatch(api, spot, port, change):
    """B는 후보 전체를 다시 만들어 대조한다. 값만 다른 후보는 B가 낸 오류가 그대로 나온다."""
    a, b, found = real_calls(api, spot)
    candidate, selected = select(api, found, a, b)
    before = everything_about(api, spot, a, b)

    def refuse(_):
        raise RuntimeError("OFFER_MISMATCH")
    port.spoil = refuse
    with pytest.raises(RuntimeError, match="OFFER_MISMATCH"):
        save(api, candidate.model_copy(update=change(candidate)), selected=selected)
    assert len(port.held) == 1 and everything_about(api, spot, a, b) == before


@pytest.mark.parametrize("damage", [
    lambda s: None, lambda s: {**s, "held_at": s["held_at"] - timedelta(seconds=1)}, lambda s: {**s, "rep_by": s["rep_by"] - timedelta(seconds=1)},
    lambda s: {**s, "calls": {}}])
def test_hold_without_the_saved_record_undoes_everything(api, spot, port, damage):
    a, b, found = real_calls(api, spot)
    candidate, selected = select(api, found, a, b)
    before = everything_about(api, spot, a, b)
    port.damage = damage
    with pytest.raises(ValueError):
        save(api, candidate, selected=selected)
    assert len(port.held) == 1 and everything_about(api, spot, a, b) == before


@pytest.mark.parametrize("accepted", [0, 1, 2])
def test_shortened_limit_moves_the_deadline(api, real, accepted):
    x = real(accepted)
    until = limit(api, x.b, 30)
    assert x.id in due(api) and close(api, x) == 0 and x.id not in due(api)
    plan = plan_of(api, x)
    assert deadlines(api, x) == (until, until) and datetime.fromisoformat(plan["total_expires_at"]) == until
    if accepted < 2:
        assert datetime.fromisoformat(plan["respond_by"]) == until
    expire(api, x)
    assert close(api, x) == 1 and state(api, x) == ("CLOSED", "RECHECK_FAILED")
    assert details(api, x) == ["DEADLINE_PASSED"] and exclusions(api, x) == 0  # 대표 마감이 먼저 끝난 것이 아니다


def test_last_consent_uses_the_shortened_total(api, real):
    x = real(1)
    until, (respond_by, _) = limit(api, x.b, 60), deadlines(api, x)
    assert close(api, x) == 0 and deadlines(api, x) == (respond_by, until) and plan_of(api, x)["deadline_reason"] == "REP_TIMEOUT"
    assert reply(api, x, x.b.rep)["is_all_accepted"] is True
    assert deadlines(api, x) == (until, until)


def test_limit_that_already_passed_closes_without_blame(api, real):
    x = real(1)
    limit(api, x.b, 1)
    time.sleep(1.2)
    assert x.id in due(api)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_EXPIRED")
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["DEADLINE_PASSED"]
    assert closed_events(api, x.a, x.b) == [1, 1] and holds(api, x) == exclusions(api, x) == 0


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("value", ["3600", "null", '"0"'])  # 걷는 시간을 알 수 없어도 늦은 것으로 본다
@pytest.mark.parametrize("accepted", [0, 1, 2])
def test_proposal_too_late_to_walk_to_is_closed_once(api, real, accepted, value, is_expired):
    """늦게 정리해도 출발할 시각이 먼저 지났으면 대표 탓이 아니다."""
    x = real(accepted)
    set_walk(api, x, value)
    if is_expired:
        expire(api, x)
    assert x.id in due(api) and (close(api, x), close(api, x)) == (1, 0)
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert closed_events(api, x.a, x.b) == [1, 1] and holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0


def test_leaving_exactly_on_time_is_not_late():
    from matching.proposals import _is_walk_late
    at, moment = datetime(2026, 12, 28, tzinfo=timezone.utc), timedelta(microseconds=1)
    waiting, ended = (SimpleNamespace(leave_by=at, expires_at=at + timedelta(seconds=left)) for left in (10, 0))
    assert [_is_walk_late(waiting, now) for now in (at - moment, at, at + moment)] == [False, False, True]
    assert not _is_walk_late(ended, at + moment)  # 마감이 함께 끝났으면 마감이 먼저다
    assert not _is_walk_late(SimpleNamespace(leave_by=None, expires_at=at), at + moment)


def jump_after(patch, name, seconds):
    """repository의 name을 부른 뒤로는 DB 시각이 seconds만큼 지난 것으로 읽힌다."""
    from matching import repository
    real, clock, passed = getattr(repository, name), repository.db_now, []

    async def act(conn, *args):
        result = await real(conn, *args)
        passed.append(name)
        return result

    async def db_now(conn):
        return await clock(conn) + timedelta(seconds=seconds if passed else 0)
    patch.setattr(repository, name, act)
    patch.setattr(repository, "db_now", db_now)
    return passed


@pytest.mark.parametrize("decision", ["ACCEPTED", "DECLINED"])
def test_reply_is_not_saved_when_it_becomes_too_late_to_walk(api, real, monkeypatch, decision):
    x = real()
    set_walk(api, x, "100")  # 승차는 약 120초 뒤라 20초쯤 뒤에는 출발해야 한다
    before = traces(api, x)
    with monkeypatch.context() as patch:
        passed = jump_after(patch, "save_decision", 30)
        reply(api, x, x.a.rep, decision, 409, "PROPOSAL_CLOSED")
    assert passed == ["save_decision"] and traces(api, x) == before and saved_keys(api, x.a.rep) == 0
    assert api.sql("select decision, reply_receipt from offer_parties where proposal_id = %s", x.id) == [(None, None)] * 2


def test_walk_is_checked_again_right_before_the_hand_over(api, port, real, monkeypatch):
    x = real(2)
    set_walk(api, x, "100")
    with monkeypatch.context() as patch:
        passed = jump_after(patch, "lock_handoff", 40)
        assert hand_over(api, x) is None
    assert passed == ["lock_handoff"] and port.requested == 0
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


# 아래는 자리가 바뀐 회원, 사라진 응답 이력, 함께 넘길 일, 실제 배차가 남긴 근거의 손상


def snap(api, x, value, *path):
    """확보 근거의 path를 value(JSON 글)로 바꾼다. None이면 지운다."""
    if value is None:
        api.sql("update dispatch_context set snapshot = snapshot #- %s::text[] where proposal_id = %s", list(path), x.id)
    else:
        api.sql("update dispatch_context set snapshot = jsonb_set(snapshot, %s::text[], %s::jsonb) where proposal_id = %s", list(path), value, x.id)


@pytest.mark.parametrize("is_ended", [False, True])
@pytest.mark.parametrize("seat", [0, 1])  # 대표끼리 바뀌었거나, a의 동행과 b의 대표가 바뀌었다
def test_members_who_changed_seats_see_nothing(api, real, seat, is_ended):
    """확보한 뒤 상대 일행의 자리로 옮긴 회원에게는 그 일행의 금액과 결정을 보이지 않고, 조회로 무엇도 바꾸지 않는다."""
    x, headers = real(), key()
    first = reply(api, x, x.a.rep, headers=headers)
    if is_ended:
        reply(api, x, x.b.rep, "DECLINED")
    moved, other, stayed = x.a.people[seat], x.b.rep, x.a.people[1 - seat]
    api.sql("update party_members set member_id = case participant_id when %s then %s else %s end where participant_id = any(%s)",
            moved.participant, other.id, moved.id, [moved.participant, other.participant])
    before = traces(api, x)
    for who, call in ((moved, x.b), (other, x.a)):
        api("GET", f"/customer/dispatch-proposals/{x.id}", who.token, 404, "PROPOSAL_NOT_FOUND")
        for path in ("matching", "dispatch"):
            assert api("GET", f"/customer/calls/{call.id}/{path}", who.token)["proposal"] is None
        for decision in ("ACCEPTED", "DECLINED"):
            reply(api, x, who, decision, 403, "NOT_REPRESENTATIVE")
    assert traces(api, x) == before
    assert reply(api, x, x.a.rep, headers=headers) == first  # 자리를 옮겼어도 같은 키에는 처음 결과를 준다
    seen = api("GET", f"/customer/dispatch-proposals/{x.id}", stayed.token)  # 자리를 지킨 일행은 계속 본다
    assert (seen["call_id"], seen["status"]) == (x.a.id, "CLOSED") and exclusions(api, x) == (1 if is_ended else 0)
    assert api("GET", f"/customer/calls/{x.a.id}/matching", stayed.token)["proposal"]["proposal_id"] == x.id


@pytest.mark.parametrize("value", [None, "null", "{}", '"x"'])
def test_basis_without_the_members_lets_nobody_in(api, real, value):
    x = real()
    snap(api, x, value, "calls", x.a.id, "members")
    before = traces(api, x)
    api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token, 404, "PROPOSAL_NOT_FOUND")
    assert api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)["proposal"] is None
    reply(api, x, x.a.rep, status=403, error="NOT_REPRESENTATIVE")
    assert traces(api, x) == before and x.id in due(api)
    assert close(api, x) == 1 and details(api, x) == ["HOLD_LOST"] and exclusions(api, x) == 0


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("lost", ["ANSWER", "RECEIPT", "DECISION", "TIME", "OTHER_TIME"])
def test_lost_answer_is_not_overwritten(api, pair, lost, is_expired):
    """첫 수락의 이력, 영수증, 결정, 시각 가운데 하나만 사라지거나 바뀌어도 반대 결정을 새로 받지 않고, 마감이 지났어도 대표 탓으로 보지 않는다."""
    x = pair()
    reply(api, x, x.a.rep)
    if lost == "ANSWER":
        api.sql("delete from dispatch_events where proposal_id = %s and kind = 'REP_ACCEPTED'", x.id)
    else:
        change = {"RECEIPT": "reply_receipt = null", "DECISION": "decision = null", "TIME": "replied_at = null",
                  "OTHER_TIME": "replied_at = replied_at + interval '1 second'"}[lost]
        api.sql(f"update offer_parties set {change} where proposal_id = %s and call_id = %s", x.id, x.a.id)
    if is_expired:
        expire(api, x)

    def answers():
        return api.sql("select decision, replied_at, reply_receipt from offer_parties where proposal_id = %s order by call_id", x.id)
    before = answers()
    assert x.id in due(api)
    error = "PROPOSAL_CLOSED" if lost in ("ANSWER", "DECISION") else "PROPOSAL_ALREADY_RESPONDED"
    for decision in ("DECLINED", "ACCEPTED"):
        reply(api, x, x.a.rep, decision, 409, error)
    assert answers() == before and state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]
    assert exclusions(api, x) == holds(api, x) == 0 and "REP_DECLINED" not in kinds(api, x)
    assert api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)["replied_at"] is None  # 지금 시각으로 채우지 않는다


def test_answer_of_an_old_version_is_not_damage(api, pair):
    x = pair()
    reply(api, x, x.a.rep)
    api.sql("update proposals set version = 2 where proposal_id = %s", x.id)
    assert x.id not in due(api) and close(api, x) == 0 and state(api, x) == ("REP_PENDING", None)
    assert reply(api, x, x.a.rep, version=2)["decision"] == "ACCEPTED"


def add_job(api, x, version):
    return add(api, "dispatch_events", proposal_id=x.id, call_id=x.a.id, kind="DRIVER_SEARCH_REQUESTED", actor="SYSTEM", version=version)


@pytest.mark.parametrize("is_reply", [False, True])
def test_old_job_of_a_handed_over_proposal_does_not_ask_dispatch(api, agreed, dispatch, monkeypatch, is_reply):
    """지금 version은 이미 넘겼고 옛일만 남았다. 일만 끝내고 B의 점유와 마감은 건드리지 않는다."""
    x = agreed
    assert consume(api, x) == x.id
    add_job(api, x, 0)
    asked, before = lose_hold(dispatch, monkeypatch), (traces(api, x), deadlines(api, x), plan_of(api, x))
    if is_reply:
        assert reply(api, x, x.a.rep)["status"] == "DRIVER_PENDING" and unfinished(api, x) == 1
    assert consume(api, x) is None and unfinished(api, x) == 0
    assert asked == [] and (traces(api, x), deadlines(api, x), plan_of(api, x)) == before and rounds(api, x) == [(1, 1)]


@pytest.mark.parametrize("which", ["min", "max"])
def test_jobs_of_one_version_are_handed_over_together(api, agreed, which):
    x = agreed
    add_job(api, x, 1)
    before = traces(api, x)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(f"select 1 from dispatch_events where dispatch_event_id = (select {which}(dispatch_event_id) from dispatch_events"
                      " where proposal_id = %s and kind = 'DRIVER_SEARCH_REQUESTED') for update", (x.id,))
        assert consume(api, x) is None
        assert unfinished(api, x) == 2 and rounds(api, x) == [] and traces(api, x) == before
        other.rollback()
    assert consume(api, x) == x.id and rounds(api, x) == [(1, 1)] and unfinished(api, x) == 0


def test_conditions_are_shared_with_other_readers(api, agreed):
    x = agreed
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute("select 1 from call_conditions where call_id = any(%s) for share", ([x.a.id, x.b.id],))
        assert consume(api, x) == x.id
        other.rollback()


def test_nothing_is_written_when_the_calls_are_not_all_locked(api, spot, dispatch, monkeypatch):
    from matching import repository
    from matching.proposals import StaleCandidate
    a, b, found = two_calls(api, spot)
    selected, before = register(api, found), (everything_about(api, spot, a, b), stored(api, a))

    async def lock_calls(*args, **kw):
        return False
    with monkeypatch.context() as patch:
        patch.setattr(repository, "lock_calls", lock_calls)
        with pytest.raises(StaleCandidate, match="잠그는 사이"):
            save(api, found, selected=selected)
        edit(api, a, 0, 409, "VERSION_CONFLICT", walk_limit_minutes=3)
    assert dispatch.held == [] and (everything_about(api, spot, a, b), stored(api, a)) == before
    save(api, found, selected=selected)


def test_offer_that_vanishes_while_locking_stops_this_turn(api, pair, monkeypatch):
    from matching import repository
    x, real_lock = pair(), repository.lock_calls
    api.sql("update calls set status = 'REQUESTED', active_proposal_id = null where call_id = %s", x.b.id)

    async def lock_calls(*args, **kw):
        is_locked = await real_lock(*args, **kw)
        api.sql("delete from offer_parties where proposal_id = %s and call_id = %s", x.id, x.b.id)
        return is_locked
    with monkeypatch.context() as patch:
        patch.setattr(repository, "lock_calls", lock_calls)
        assert close(api, x) == 0 and state(api, x) == ("REP_PENDING", None) and holds(api, x) == 1
    assert close(api, x) == 1 and details(api, x) == ["OFFER_INVALID"]


def save_basis(api, x, walk=0, detour=None):
    """RealDispatch의 간단한 근거를 실제 배차가 남기는 모양으로 채운다. walk와 detour(초)를 주면 모두 그만큼 걷고 돌아간 것으로 남긴다."""
    from core.http import utc_z
    ids = [x.a.id, x.b.id]
    api.sql("update members set status = 'ACTIVE', phone_verified = true where member_id = any(%s)", [p.id for c in (x.a, x.b) for p in c.people])
    api.sql("update calls set wait_limit_at = requested_at + interval '30 minutes' where call_id = any(%s)", ids)
    api.sql("update reservations set end_at = start_at + interval '60 seconds' where proposal_id = %s", x.id)
    (snapshot, quote_id, location, bay, seats, pickup_at, result, held_at, quote_until), = api.sql(
        "select x.snapshot, x.quote_id, z.location::text, r.bay_id, r.seat_count, p.pickup_at, j.result_body, x.held_at, x.quote_until from dispatch_context x"
        " join zones z using (zone_id) join reservations r using (proposal_id) join proposals p using (proposal_id) join dispatch_jobs j using (job_id)"
        " where proposal_id = %s", x.id)
    calls = snapshot["calls"]
    drops = dict(api.sql("select m.participant_id, m.dropoff::text from party_members m join calls c using (party_id) where c.call_id = any(%s)", ids))
    for call_id, version, policy, party, route, requested_at, wait_limit in api.sql(
            "select c.call_id, c.version, c.policy_id, c.party_id, y.route_version, c.requested_at, k.wait_limit from calls c join parties y using (party_id)"
            " join call_conditions k using (call_id) where c.call_id = any(%s)", ids):
        calls[call_id] |= {"version": version, "policy_id": policy, "party_id": party, "party_route_version": route, "requested_at": requested_at.isoformat(),
                           "wait_limit": wait_limit, "walk_seconds": walk,
                           "participants": [who for who, in api.sql("select participant_id from party_members where party_id = %s order by participant_id", party)],
                           "dropoffs": {who: drops[who] for who in calls[call_id]["members"]},
                           "rep_id": next(c.rep.participant for c in (x.a, x.b) if c.id == call_id)}
        for member in calls[call_id]["members"].values():
            add(api, "dispatch_member_holds", member_id=member, proposal_id=x.id, call_id=call_id)
        add(api, "dispatch_events", proposal_id=x.id, call_id=call_id, kind="HELD", actor="SYSTEM", version=1, created_at=held_at)
    fares = [{"call_id": call_id, "solo_estimate_krw": solo, "pooled_estimate_krw": pooled, "offered_cap_krw": cap, "shares": []}
             for call_id, solo, pooled, cap in api.sql("select call_id, solo_est, pooled_est, cap from offer_parties where proposal_id = %s", x.id)]
    quote = {"quote_id": quote_id, "valid_until": quote_until.isoformat(), "parties": fares}
    api.sql("update dispatch_quotes set quote_body = %s where quote_id = %s", json.dumps(quote), quote_id)
    # 작업의 후보에는 승차 시각과 구간도 있고, 확보할 때 그 경로에 세 가지를 덧붙여 근거로 남긴다
    job = result["candidates"][0]
    job |= {"route_plan_id": x.found.route_plan_id, "route_plan_version": x.found.route_plan_version,
            "route_plan": {**job["route_plan"], "pickup_at": utc_z(pickup_at), "legs": [{"from": "a", "to": "b"}]}}
    if detour is not None:
        job["route_plan"]["passenger_times"] = [{**t, "detour_seconds": detour} for t in job["route_plan"]["passenger_times"]]
        api.sql("update offer_parties set detour = %s where proposal_id = %s", detour, x.id)
    api.sql("update dispatch_jobs set result_body = %s where job_id = %s", json.dumps(result), x.selected.job_id)
    route = {"candidate_id": job["candidate_id"], "route_plan_id": job["route_plan_id"], "version": job["route_plan_version"], **job["route_plan"]}
    api.sql("update dispatch_context set snapshot = %s where proposal_id = %s", json.dumps({
        "quote": quote, "route_plan": route, "shown": {**x.found.model_dump(mode="json"), "pickup_at": utc_z(pickup_at)},
        "policy_revision": 1, "stop_seconds": 60, "bay_id": bay,
        "pickup_point_id": x.found.pickup_point_id, "seat_count": seats, "as_of": utc_z(datetime.now(timezone.utc) + minutes(1)), "location": location,
        "calls": calls}), x.id)


@pytest.fixture
def basis(api, real):
    def go(accepted=0, later=120, **measured):
        x = real(accepted, later)
        save_basis(api, x, **measured)
        return x
    return go


@pytest.mark.parametrize("accepted", [0, 1, 2])
def test_sound_basis_is_left_alone(api, port, basis, monkeypatch, accepted):
    """멀쩡하면 제안을 지정하지 않은 정리가 고르지 않는다. 시간만 지나 B가 점유를 잃었다고 하면 전처럼 대표가 답하지 않은 것이다."""
    x = basis(accepted)
    before = traces(api, x)
    assert x.id not in due(api) and close(api, x) == 0 and traces(api, x) == before
    assert api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.people[1].token)["call_id"] == x.a.id
    asked = lose_hold(port, monkeypatch)
    expire(api, x)
    assert x.id in due(api) and close(api, x) == 1 and asked == [x.id]
    assert details(api, x) == (["DEADLINE_PASSED"] if accepted == 2 else ["REP_TIMEOUT"]) and exclusions(api, x) == (0 if accepted == 2 else 1)


OF_ZONE = "where zone_id = (select zone_id from dispatch_context where proposal_id = %s)"
OF_MEMBERS = "where member_id in (select member_id from dispatch_member_holds where proposal_id = %s)"
ONE_HELD = ("where kind = 'HELD' and proposal_id = %s"
            " and call_id = (select min(o.call_id) from offer_parties o where o.proposal_id = dispatch_events.proposal_id)")
OF_JOB = "where job_id = (select job_id from dispatch_context where proposal_id = %s)"
# 원래 작업의 경로에서 하나만 사라졌다. B의 근거에는 그대로 남아 있다
JOB_ROUTE_LOST = [f"update dispatch_jobs set result_body = result_body #- '{{candidates,0,route_plan,{name}}}' {OF_JOB}"
                  for name in ("stops", "legs", "passenger_times", "pickup_at")]


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("accepted", [0, 2])
@pytest.mark.parametrize("damage", [
    "update proposals set route_plan = jsonb_set(route_plan, '{stops}', jsonb_build_array(route_plan -> 'stops' -> 1, route_plan -> 'stops' -> 0,"
    " route_plan -> 'stops' -> 2)) where proposal_id = %s",
    "update proposals set route_plan = route_plan - 'distance_meters' where proposal_id = %s",
    "update proposals set route_plan = jsonb_set(route_plan, '{duration_seconds}', 'null') where proposal_id = %s",
    "update proposals set pickup_at = pickup_at + interval '1 second' where proposal_id = %s",
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{route_plan,pickup_at}', '\"2026-01-01T00:00:00Z\"') where proposal_id = %s",
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{route_plan,passenger_times,0,detour_seconds}', '9999') where proposal_id = %s",
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{quote,parties,0,shares}', '[1]') where proposal_id = %s",
    "update offer_parties set solo_est = solo_est + 1 where proposal_id = %s", "update offer_parties set cap = null where proposal_id = %s",
    "update offer_parties set wait = wait + 1 where proposal_id = %s", "update offer_parties set detour = detour + 1 where proposal_id = %s",
    "update calls set version = version + 1 where active_proposal_id = %s", "update calls set wait_limit_at = null where active_proposal_id = %s",
    "delete from dispatch_member_holds where member_id = (select min(member_id) from dispatch_member_holds where proposal_id = %s)",
    f"update members set phone_verified = false {OF_MEMBERS}", f"update party_members set pool_consent_at = null {OF_MEMBERS}",
    f"update zones set status = 'CLOSED' {OF_ZONE}", f"update dispatch_pickup_policy set revision = 2 {OF_ZONE}",
    f"update dispatch_pickup_policy set stop_seconds = 61 {OF_ZONE}",
    "update reservations set end_at = end_at + interval '1 second' where proposal_id = %s", "update reservations set seat_count = 4 where proposal_id = %s",
    # a의 두 사람이 내리는 곳이 서로 바뀌었다. 대표에게 보인 경로는 그대로다
    "update dispatch_context set snapshot = jsonb_set(jsonb_set(snapshot, '{route_plan,stops,0,alight}', snapshot #> '{route_plan,stops,2,alight}'),"
    " '{route_plan,stops,2,alight}', snapshot #> '{route_plan,stops,0,alight}') where proposal_id = %s",
    "update dispatch_context set snapshot = snapshot #- '{route_plan,stops,2}' where proposal_id = %s",
    "update dispatch_context set snapshot = snapshot #- '{route_plan,passenger_times,2}' where proposal_id = %s",
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{route_plan,passenger_times,1}', snapshot #> '{route_plan,passenger_times,0}')"
    " where proposal_id = %s",
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{quote,parties,1}', snapshot #> '{quote,parties,0}') where proposal_id = %s",
    *(f"update dispatch_context set snapshot = jsonb_set(snapshot, '{{{path}}}', '\"other\"') where proposal_id = %s"
      for path in ("route_plan,candidate_id", "route_plan,route_plan_id", "quote,quote_id", "pickup_point_id")),
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{route_plan,version}', '2') where proposal_id = %s",
    "update dispatch_jobs set result_body = '{}' where job_id = (select job_id from dispatch_context where proposal_id = %s)",
    *JOB_ROUTE_LOST,
    # 작업의 경로 안에 후보의 식별자와 같은 이름이 있다. 값이 같아도, 후보의 틀린 값을 가려도 받아들이지 않는다
    f"update dispatch_jobs set result_body = jsonb_set(result_body, '{{candidates,0,route_plan,version}}', '1') {OF_JOB}",
    "update dispatch_jobs set result_body = jsonb_set(jsonb_set(result_body, '{candidates,0,route_plan_version}', '9'),"
    f" '{{candidates,0,route_plan,version}}', '1') {OF_JOB}",
    f"update dispatch_jobs set result_body = jsonb_set(result_body, '{{candidates,0,route_plan_version}}', 'true') {OF_JOB}",
    f"update dispatch_jobs set result_body = jsonb_set(result_body, '{{candidates,0,route_plan,extra}}', '1') {OF_JOB}",
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{route_plan,extra}', '1') where proposal_id = %s",
    # 확보한 시각, 두 호출의 HELD 이력, 원래 한도와 예약의 마감. 예약이 사라졌거나 까닭 없이 줄거나 늘었으면 마감이 지났어도 잃은 것이다
    "update dispatch_context set held_at = held_at - interval '1 second' where proposal_id = %s",
    f"update dispatch_events set created_at = created_at + interval '1 microsecond' {ONE_HELD}", f"delete from dispatch_events {ONE_HELD}",
    "update dispatch_context set secure_by = secure_by - interval '1 second' where proposal_id = %s",
    "update dispatch_context set quote_until = quote_until - interval '1 second' where proposal_id = %s",
    f"update dispatch_pickup_policy set cutoff_lead_seconds = 1 {OF_ZONE}",
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{shown,pickup_at}', '\"2026-01-01T00:00:00Z\"') where proposal_id = %s",
    *(f"update dispatch_jobs set request_body = {value} where job_id = (select job_id from dispatch_context where proposal_id = %s)" for value in (
        "jsonb_set(request_body, '{calls,0,wait_limit_at}', 'null')", "jsonb_set(request_body, '{calls,0,wait_limit_at}', '\"2026-01-01T00:00:00Z\"')",
        "request_body #- '{calls,1}'", "jsonb_set(request_body, '{calls,1}', request_body #> '{calls,0}')", "request_body - 'calls'")),
    "update reservations set expires_at = expires_at + interval '1 second' where proposal_id = %s",
    "update reservations set expires_at = expires_at - interval '1 second' where proposal_id = %s",
    "delete from reservations where proposal_id = %s"])
def test_damaged_basis_is_lost_whatever_dispatch_says(api, port, basis, monkeypatch, damage, accepted, is_expired):
    """제안을 지정하지 않아도 골라낸다. B는 모든 손상을 보지는 않아 살아 있다고 답할 수 있으므로 묻지 않고 닫는다. 마감이 지났어도 대표 탓으로 보지 않는다."""
    x = basis(accepted)
    assert x.id not in due(api)
    api.sql(damage, x.id)
    asked = lose_hold(port, monkeypatch, answer=True)
    if is_expired:
        expire(api, x)
    assert x.id in due(api)
    if accepted == 2:
        assert hand_over(api, x) is None and port.requested == 0 and close(api, x) == 0
    else:
        assert (close(api, x), close(api, x)) == (1, 0)
    assert asked == []
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


ONE_WALK = "array['calls', (select min(o.call_id) from offer_parties o where o.proposal_id = dispatch_context.proposal_id), 'walk_seconds']"


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("accepted", [0, 2])
@pytest.mark.parametrize("damage", [
    *(f"update dispatch_context set snapshot = {value} where proposal_id = %s" for value in (
        "snapshot #- '{shown,pickup_at}'", "snapshot #- '{quote,valid_until}'",
        "'null'", "'{}'", "snapshot - 'shown'", "jsonb_set(snapshot, '{shown}', 'null')", "snapshot - 'route_plan'", "jsonb_set(snapshot, '{route_plan}', 'null')",
        "snapshot #- '{route_plan,passenger_times}'", "jsonb_set(snapshot, '{quote}', 'null')", "snapshot - 'calls'",
        f"snapshot #- {ONE_WALK}", f"jsonb_set(snapshot, {ONE_WALK}, 'null')", f"jsonb_set(snapshot, {ONE_WALK}, '\"0\"')",
        f"jsonb_set(snapshot, {ONE_WALK}, '10000000000000000')", f"jsonb_set(snapshot, {ONE_WALK}, '86401')", f"jsonb_set(snapshot, {ONE_WALK}, '1e999')",
        "snapshot #- '{route_plan,candidate_id}'", "snapshot #- '{route_plan,route_plan_id}'", "snapshot #- '{route_plan,version}'",
        "snapshot #- '{route_plan,pickup_at}'", "snapshot #- '{quote,quote_id}'", "snapshot - 'pickup_point_id'", "snapshot - 'bay_id'",
        "jsonb_set(snapshot, '{route_plan,version}', 'true')", "snapshot #- '{route_plan,stops,0,alight}'",
        f"snapshot #- {ONE_WALK.replace('walk_seconds', 'dropoffs')}")),
    *(f"update proposals set route_plan = {value} where proposal_id = %s" for value in (
        "'null'", "'[]'", "route_plan - 'stops'", "jsonb_set(route_plan, '{stops}', 'null')", "jsonb_set(route_plan, '{stops}', '[{}]')",
        "jsonb_set(route_plan, '{parties}', '[null, 1]')", "jsonb_set(route_plan, '{total_expires_at}', '\"x\"')")),
    "delete from dispatch_context where proposal_id = %s"])
def test_unreadable_basis_is_closed_without_asking_dispatch(api, port, basis, monkeypatch, damage, accepted, is_expired):
    x = basis(accepted)
    api.sql(damage, x.id)

    async def is_held(conn, proposal_id):
        raise KeyError(proposal_id)
    monkeypatch.setattr(port, "is_held", is_held)
    if is_expired:
        expire(api, x)
    assert x.id in due(api) and (close(api, x), close(api, x)) == (1, 0)
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


@pytest.mark.parametrize("plan, stops, companions", [
    ("'null'", 0, 0), ("'[]'", 0, 0), ("route_plan - 'stops' - 'parties'", 0, 0), ("jsonb_set(route_plan, '{stops}', '{\"a\": 1}')", 0, 1),
    ("jsonb_set(route_plan, '{stops,0}', '{\"sequence\": \"1\"}')", 2, 1), ("jsonb_set(route_plan, '{parties}', '[null, {}]')", 3, 0)])
def test_unreadable_plan_can_still_be_viewed(api, basis, plan, stops, companions):
    """조회가 제안을 닫고, 닫은 뒤에도 오류 없이 읽을 수 있는 것만 보여 준다."""
    x = basis()
    api.sql(f"update proposals set route_plan = {plan} where proposal_id = %s", x.id)
    for _ in range(2):
        seen = api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)
        assert (seen["status"], seen["close_reason"], len(seen["stops"]), seen["companion_count"]) == ("CLOSED", "RECHECK_FAILED", stops, companions)
    assert details(api, x) == ["HOLD_LOST"]


# 아래는 확보한 뒤 좁아진 한도, 사라진 확보 근거, 앞당겨진 전체 마감, 남이 쥔 할 일, 줄까지 사라진 취소


@pytest.mark.parametrize("when", ["BEFORE", "EXACT", "AFTER"])
@pytest.mark.parametrize("accepted", [0, 1, 2])
@pytest.mark.parametrize("is_tightened", [False, True])
@pytest.mark.parametrize("column, measured", [("walk_limit", {"walk": 90}), ("detour_limit", {"detour": 90})])
def test_limit_tightened_below_the_plan_is_not_a_timeout(api, port, basis, monkeypatch, column, measured, is_tightened, accepted, when):
    """90초를 걷거나 돌아가는데 한도가 2분에서 1분이 됐다. 그대로면 전처럼 마감으로만 끝난다. B는 늘 살아 있다고 답한다."""
    from matching import repository
    x = basis(accepted, later=300, **measured)
    api.sql(f"update call_conditions set {column} = 2 where call_id = any(%s)", [x.a.id, x.b.id])
    assert x.id not in due(api)
    if is_tightened:
        api.sql(f"update call_conditions set {column} = 1 where call_id = %s", x.b.id)
        assert x.id in due(api)
    asked = lose_hold(port, monkeypatch, answer=True)
    if when == "AFTER":
        expire(api, x)
    elif when == "EXACT":
        deadline = deadlines(api, x)[0]

        async def db_now(conn):
            return deadline
        monkeypatch.setattr(repository, "db_now", db_now)
    is_closed = is_tightened or when != "BEFORE"
    assert close(api, x) == is_closed and asked == ([] if is_tightened else [x.id])
    is_timeout = is_closed and not is_tightened and accepted < 2
    reason = "HOLD_LOST" if is_tightened else "REP_TIMEOUT" if is_timeout else "DEADLINE_PASSED"
    assert details(api, x) == ([reason] if is_closed else []) and exclusions(api, x) == is_timeout and holds(api, x) == (not is_closed)


def member_holds(api, x):
    return api.sql("select member_id, call_id from dispatch_member_holds where proposal_id = %s order by member_id", x.id)


def held_state(api, x):
    """제안과 B의 점유 전부. 닫다가 되돌아가면 그대로여야 한다."""
    return traces(api, x), owners(api, x.a, x.b), member_holds(api, x), unfinished(api, x)


def lose_context(api, x):
    api.sql("delete from dispatch_context where proposal_id = %s", x.id)


@pytest.mark.parametrize("is_ended", [False, True])
def test_lost_context_shows_nothing_and_is_never_half_closed(api, port, basis, is_ended):
    """확보 근거가 사라진 뒤 두 대표가 자리를 바꿨다. HELD 이력이 남아 있으므로 끝난 뒤에도 아무도 볼 수 없다. B가 풀지 못하면 닫지도 않는다."""
    from core.http import ApiError
    x = basis(1)
    port.is_strict = True
    if is_ended:
        reply(api, x, x.b.rep, "DECLINED")
        assert member_holds(api, x) == []
    lose_context(api, x)
    one, other = x.a.rep, x.b.rep
    api.sql("update party_members set member_id = case participant_id when %s then %s else %s end where participant_id = any(%s)",
            one.participant, other.id, one.id, [one.participant, other.participant])
    before, keys = held_state(api, x), {who.id: saved_keys(api, who) for who in (*x.a.people, other)}
    for who, call in ((one, x.b), (other, x.a), (x.a.people[1], x.a)):
        api("GET", f"/customer/dispatch-proposals/{x.id}", who.token, 404, "PROPOSAL_NOT_FOUND")
        for path in ("matching", "dispatch"):
            assert api("GET", f"/customer/calls/{call.id}/{path}", who.token)["proposal"] is None
        for decision in ("ACCEPTED", "DECLINED"):
            reply(api, x, who, decision, 403, "NOT_REPRESENTATIVE")
        assert saved_keys(api, who) == keys[who.id]  # 거절된 요청의 키는 남지 않는다
    assert held_state(api, x) == before
    if is_ended:
        assert close(api, x) == 0
        return
    for _ in range(2):
        assert x.id in due(api)
        with pytest.raises(ApiError) as failed:
            close(api, x)
        assert failed.value.error == "DISPATCH_UNAVAILABLE" and held_state(api, x) == before
    port.is_strict = False  # B가 풀 수 있게 되면 닫힌다
    assert close(api, x) == 1 and details(api, x) == ["HOLD_LOST"] and holds(api, x) == 0 and member_holds(api, x) == []


@pytest.mark.parametrize("accepted", [0, 2])
@pytest.mark.parametrize("name", ["route_plan", "bay_id"])
def test_failed_release_undoes_the_closing(api, port, basis, name, accepted):
    """B가 푸는 데 필요한 칸이 없으면 오류를 내고 모두 되돌아가 다음에 다시 한다. 값이 null인 것은 풀 수 있다."""
    x = basis(accepted)
    port.is_strict = True
    snap(api, x, None, name)
    before = held_state(api, x)
    for _ in range(2):
        with pytest.raises(KeyError):
            close(api, x)
        assert held_state(api, x) == before and x.id in due(api)
    snap(api, x, "null", name)
    assert close(api, x) == 1 and details(api, x) == ["HOLD_LOST"]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and member_holds(api, x) == []


@pytest.mark.parametrize("left", ["HELD", "RESERVED", "OCCUPIED", "MEMBER", "CALL"])
def test_anything_left_after_the_release_undoes_the_closing(api, port, basis, monkeypatch, left):
    from core.http import ApiError
    x, release = basis(), port.release
    kept = {**{status: (f"update reservations set status = '{status}' where proposal_id = %s", (x.id,)) for status in ("HELD", "RESERVED", "OCCUPIED")},
            "MEMBER": ("insert into dispatch_member_holds (member_id, proposal_id, call_id) values (%s, %s, %s)", (x.a.rep.id, x.id, x.a.id)),
            "CALL": ("update calls set status = 'PROVISIONAL', active_proposal_id = %s where call_id = %s", (x.id, x.a.id))}[left]

    async def partly(conn, proposal_id, reason):
        await release(conn, proposal_id, reason)
        await conn.execute(*kept)
    expire(api, x)
    before = held_state(api, x)
    with monkeypatch.context() as patch:
        patch.setattr(port, "release", partly)
        with pytest.raises(ApiError):
            close(api, x)
    assert held_state(api, x) == before
    assert close(api, x) == 1 and details(api, x) == ["REP_TIMEOUT"] and exclusions(api, x) == 1


def test_one_stuck_proposal_does_not_block_the_sweep(api, port, basis, monkeypatch):
    from core.http import ApiError
    from matching import proposals, repository
    stuck, other = basis(), basis()
    port.is_strict = True
    lose_context(api, stuck)
    expire(api, other)

    async def ended(*args):
        return [stuck.id, other.id]
    with monkeypatch.context() as patch:
        patch.setattr(repository, "ended_proposals", ended)
        with pytest.raises(ApiError):
            run(api, proposals.close_expired)
    assert state(api, stuck) == ("REP_PENDING", None) and state(api, other) == ("CLOSED", "REP_TIMEOUT")
    port.is_strict = False
    assert close(api, stuck) == 1


@pytest.mark.parametrize("is_real", [False, True])
@pytest.mark.parametrize("total", ["(route_plan ->> 'respond_by')::timestamptz - interval '1 second'", "clock_timestamp() - interval '1 second'",
                                   "(route_plan ->> 'held_at')::timestamptz"])
def test_total_deadline_before_the_reply_deadline_is_damage(api, request, total, is_real):
    """대표 마감보다 먼저 끝나는 전체 마감으로 둘째 수락을 받아 기사를 찾지 않는다."""
    if is_real:  # basis는 연결된 배차를 바꾸므로 pair와 함께 받지 않는다
        x = request.getfixturevalue("basis")(1)
    else:
        x = request.getfixturevalue("pair")()
        reply(api, x, x.a.rep)
    api.sql(f"update proposals set route_plan = jsonb_set(route_plan, '{{total_expires_at}}', to_jsonb({total})) where proposal_id = %s", x.id)
    assert x.id in due(api)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_CLOSED")
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x) and holds(api, x) == exclusions(api, x) == 0


def test_lost_reply_time_is_not_made_up_after_the_hand_over(api, agreed):
    x = agreed
    assert consume(api, x) == x.id
    api.sql("update offer_parties set replied_at = null where proposal_id = %s and call_id = %s", x.id, x.a.id)
    before = traces(api, x)
    reply(api, x, x.a.rep, status=409, error="PROPOSAL_ALREADY_RESPONDED")
    seen = api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)
    assert (seen["decision"], seen["replied_at"]) == ("ACCEPTED", None) and traces(api, x) == before


@pytest.mark.parametrize("jobs", [1, 2])
@pytest.mark.parametrize("path", ["consume", "close", "reply", "view"])
def test_busy_job_undoes_the_shortened_deadline(api, port, real, monkeypatch, path, jobs):
    """지금 version의 일을 남이 하나라도 쥐고 있으면 B와 매칭이 앞당긴 마감까지 되돌린다. 풀리면 한 번만 넘긴다."""
    from core.http import utc_z
    x, sent = real(2), []
    if jobs == 2:
        add_job(api, x, 1)

    async def request_driver(conn, proposal_id, version):
        sent.append((proposal_id, version))
    monkeypatch.setattr(port, "request_driver", request_driver)

    def everything():
        return held_state(api, x), deadlines(api, x), plan_of(api, x), api.sql("select rep_by from dispatch_context where proposal_id = %s", x.id)
    until, before = limit(api, x.b, 30), everything()
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute("select 1 from dispatch_events where dispatch_event_id = (select max(dispatch_event_id) from dispatch_events"
                      " where proposal_id = %s and kind = 'DRIVER_SEARCH_REQUESTED') for update", (x.id,))
        if path == "consume":
            assert hand_over(api, x) is None
        elif path == "close":
            assert close(api, x) == 0
        elif path == "reply":  # 새 키로 같은 답을 다시 보냈다
            seen = reply(api, x, x.a.rep)
            assert (seen["status"], seen["expires_at"]) == ("DRIVER_PENDING", utc_z(before[1][0]))
        else:
            assert api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)["matching_status"] == "DISPATCHING"
        assert everything() == before and sent == []
        other.rollback()
    assert hand_over(api, x) == x.id and deadlines(api, x) == (until, until) and unfinished(api, x) == 0
    assert hand_over(api, x) is None and sent == [(x.id, 1)]


def lose_canceled_offer(api, x, call):
    """취소하며 호출과 회원을 놓은 뒤 그 일행의 줄까지 사라졌다."""
    cancel(api, call)
    api.sql("delete from dispatch_member_holds where proposal_id = %s and call_id = %s", x.id, call.id)
    api.sql("delete from offer_parties where proposal_id = %s and call_id = %s", x.id, call.id)


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("accepted", [0, 1, 2])
@pytest.mark.parametrize("is_first", [True, False])
def test_cancel_wins_even_after_its_offer_is_gone(api, port, basis, is_first, accepted, is_expired):
    x = basis(accepted)
    port.is_strict = True
    gone, left = (x.a, x.b) if is_first else (x.b, x.a)
    lose_canceled_offer(api, x, gone)
    if is_expired:
        expire(api, x)
    before = call_rows(api, gone), events(api, gone.id)
    assert x.id in due(api) and (close(api, x), close(api, x)) == (1, 0)
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"]
    assert owners(api, left) == [("REQUESTED", None)] and closed_events(api, left) == [1] and member_holds(api, x) == []
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and (call_rows(api, gone), events(api, gone.id)) == before


@pytest.mark.parametrize("damage", [
    "delete from dispatch_events where proposal_id = %s and kind = 'PROPOSED' and call_id = %s",
    "update proposals set route_plan = replace(route_plan::text, call_id, 'call_other')::jsonb from calls where proposal_id = %s and call_id = %s"])
def test_canceled_call_counts_only_when_both_records_agree(api, port, basis, damage):
    """처음의 두 호출이었다는 이력과 경로가 어긋나면 취소로 단정하지 않는다."""
    x = basis()
    port.is_strict = True
    lose_canceled_offer(api, x, x.a)
    api.sql(damage, x.id, x.a.id)
    assert close(api, x) == 1 and details(api, x) == ["OFFER_INVALID"] and holds(api, x) == exclusions(api, x) == 0


def test_canceled_call_without_its_offer_is_locked_too(api, port, basis):
    x = basis(2)
    port.is_strict = True
    lose_canceled_offer(api, x, x.a)
    before = held_state(api, x)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute("select 1 from calls where call_id = %s for update", (x.a.id,))
        assert hand_over(api, x) is None and held_state(api, x) == before
        other.rollback()
    assert hand_over(api, x) is None and port.requested == 0 and details(api, x) == ["CALL_CANCELED"] and unfinished(api, x) == 0


# 아래는 실제 배차의 마감과 대조, 함께 되돌아가는 거절, B가 잠글 줄의 경합, 옛 제안, 제안을 지정하지 않은 인계


def held_time(api, x):
    return api.sql("select held_at from dispatch_context where proposal_id = %s", x.id)[0][0]


def limit_from_hold(api, x, seconds):
    """b의 대기 한도를 확보한 때부터 seconds초 뒤로 앞당긴다."""
    until = held_time(api, x) + timedelta(seconds=seconds)
    api.sql("update calls set wait_limit_at = %s where call_id = %s", until, x.b.id)
    return until


def times(api, x):
    """제안, 예약, 대표의 마감과 경로에 남긴 것 전부."""
    return deadlines(api, x), api.sql("select held_at, rep_by from dispatch_context where proposal_id = %s", x.id), plan_of(api, x)


def plan_times(api, x):
    plan = plan_of(api, x)
    return tuple(datetime.fromisoformat(plan[name]) for name in ("held_at", "respond_by", "total_expires_at"))


def allow_driver(port, monkeypatch):
    """기사 요청을 받아 준다. 요청한 제안을 차례로 준다."""
    sent = []

    async def request_driver(conn, proposal_id, version):
        sent.append(proposal_id)
    monkeypatch.setattr(port, "request_driver", request_driver)
    return sent


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("accepted", [0, 1])
@pytest.mark.parametrize("damage", [
    "update dispatch_context set rep_by = rep_by - interval '1 second' where proposal_id = %s",
    "update dispatch_context set rep_by = rep_by + interval '1 second' where proposal_id = %s",
    "update proposals set expires_at = expires_at - interval '1 second' where proposal_id = %s",
    "update proposals set expires_at = expires_at + interval '1 second' where proposal_id = %s",
    "update proposals set route_plan = jsonb_set(route_plan, '{respond_by}', to_jsonb((route_plan ->> 'respond_by')::timestamptz - interval '1 second'))"
    " where proposal_id = %s",
    "update proposals set route_plan = jsonb_set(route_plan, '{held_at}', to_jsonb((route_plan ->> 'held_at')::timestamptz + interval '1 second'))"
    " where proposal_id = %s",
    *(f"update proposals set route_plan = {value} where proposal_id = %s" for value in (
        "jsonb_set(route_plan, '{deadline_reason}', '\"DEADLINE_PASSED\"')", "jsonb_set(route_plan, '{deadline_reason}', '[]')",
        "route_plan - 'deadline_reason'", "route_plan - 'held_at'", "route_plan - 'respond_by'", "jsonb_set(route_plan, '{held_at}', 'null')"))])
def test_changed_reply_deadline_is_a_lost_hold(api, port, basis, monkeypatch, damage, accepted, is_expired):
    """대표의 마감이나 그 까닭만 바뀌었다. B가 살아 있다고 해도 묻지 않고 닫으며, 마감이 지났어도 짝을 제외하지 않는다."""
    x = basis(accepted)
    assert x.id not in due(api)
    api.sql(damage, x.id)
    asked = lose_hold(port, monkeypatch, answer=True)
    if is_expired:
        expire(api, x)
    assert x.id in due(api) and (close(api, x), close(api, x)) == (1, 0) and asked == []
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"] and holds(api, x) == exclusions(api, x) == 0


def test_past_reply_deadline_does_not_matter_after_the_consent(api, port, basis, monkeypatch):
    """전원이 동의한 뒤에는 지난 대표 마감이 어떻게 남아 있든 전체 마감까지 기사를 찾는다."""
    x, sent = basis(2), allow_driver(port, monkeypatch)
    api.sql("update dispatch_context set rep_by = rep_by - interval '20 seconds' where proposal_id = %s", x.id)
    before = times(api, x)
    assert x.id not in due(api) and close(api, x) == 0 and times(api, x) == before
    assert hand_over(api, x) == x.id and sent == [x.id]


@pytest.mark.parametrize("chosen", ["OTHER", "SAME", "NONE"])
@pytest.mark.parametrize("is_first", [True, False])
@pytest.mark.parametrize("accepted", [0, 2])
def test_each_party_keeps_its_own_zone(api, spot, basis, accepted, is_first, chosen):
    """승차 구역을 정해 둔 일행은 그 구역의 제안만 이어 간다. 정하지 않았으면 어디든 된다."""
    x, is_lost = basis(accepted), chosen == "OTHER"
    zone = make_zone(api, spot.lat + 0.0005)[0] if is_lost else spot.zone if chosen == "SAME" else None
    api.sql("update call_conditions set zone_id = %s where call_id = %s", zone, (x.a if is_first else x.b).id)
    assert (x.id in due(api)) == is_lost and close(api, x) == is_lost and details(api, x) == (["HOLD_LOST"] if is_lost else [])


@pytest.mark.parametrize("change", [lambda p: p[::-1], lambda p: p[:1], lambda p: [*p, p[0]], lambda p: [p[0], p[0]]])
def test_participants_are_compared_in_order(api, basis, change):
    x = basis()
    people, = api.sql("select snapshot #> array['calls', %s, 'participants'] from dispatch_context where proposal_id = %s", x.a.id, x.id)[0]
    assert len(people) == 2
    snap(api, x, json.dumps(change(people)), "calls", x.a.id, "participants")
    assert x.id in due(api) and close(api, x) == 1 and details(api, x) == ["HOLD_LOST"] and exclusions(api, x) == 0


@pytest.mark.parametrize("path", ["sweep", "view", "reply"])
def test_early_copy_of_the_total_deadline_is_restored(api, port, basis, monkeypatch, path):
    """경로에 남긴 전체 마감만 대표 마감 1초 뒤로 일러졌다. B가 잠근 예약이 맞으므로 닫지 않고 거기에 맞춘다."""
    from core.http import utc_z
    x, sent = basis(1), allow_driver(port, monkeypatch)
    respond_by, until = deadlines(api, x)
    api.sql("update proposals set route_plan = jsonb_set(route_plan, '{total_expires_at}', to_jsonb((route_plan ->> 'respond_by')::timestamptz"
            " + interval '1 second')) where proposal_id = %s", x.id)
    assert until - plan_times(api, x)[2] == timedelta(seconds=44) and x.id in due(api)
    if path != "reply":
        if path == "sweep":
            assert close(api, x) == 0
        else:
            assert api("GET", f"/customer/dispatch-proposals/{x.id}", x.b.rep.token)["status"] == "REP_PENDING"
        assert plan_times(api, x)[1:] == deadlines(api, x) == (respond_by, until) and x.id not in due(api)
    done = reply(api, x, x.b.rep)
    assert (done["is_all_accepted"], done["expires_at"]) == (True, utc_z(until))
    assert deadlines(api, x) == (until, until) and plan_times(api, x)[1:] == (respond_by, until)
    assert hand_over(api, x) == x.id and sent == [x.id]


@pytest.mark.parametrize("path", ["sweep", "view"])
@pytest.mark.parametrize("when", ["BEFORE", "EXACT", "AFTER"])
@pytest.mark.parametrize("seconds", [30, 60])
@pytest.mark.parametrize("accepted", [0, 1, 2])
def test_shortened_deadline_is_the_same_whenever_it_is_first_seen(api, port, basis, monkeypatch, accepted, seconds, when, path):
    """앞당겨진 한도를 마감 전에 처음 보든 지난 뒤에 처음 보든 같은 마감과 사유가 남는다."""
    from matching import repository
    x = basis(accepted, later=300)
    if when == "AFTER":
        shift(api, x, timedelta(seconds=seconds + 1))
    until = limit_from_hold(api, x, seconds)
    respond_by = min(held_time(api, x) + timedelta(seconds=45), until)
    assert x.id in due(api)
    if when == "EXACT":
        async def db_now(conn):
            return until
        monkeypatch.setattr(repository, "db_now", db_now)
    if path == "sweep":
        assert close(api, x) == (when != "BEFORE")
    else:
        api("GET", f"/customer/dispatch-proposals/{x.id}", x.b.rep.token)
    assert deadlines(api, x) == (until if accepted == 2 else respond_by, until) and plan_times(api, x)[2] == until
    if accepted < 2:
        assert plan_times(api, x)[1] == respond_by
        assert api.sql("select rep_by from dispatch_context where proposal_id = %s", x.id) == [(respond_by,)]
    if when == "BEFORE":
        assert state(api, x)[1] is None and details(api, x) == [] and x.id not in due(api)
        return
    is_timeout = accepted < 2 and respond_by < until  # 대표가 먼저 답했어야 했다
    assert details(api, x) == ["REP_TIMEOUT" if is_timeout else "DEADLINE_PASSED"] and exclusions(api, x) == is_timeout
    assert holds(api, x) == unfinished(api, x) == 0 and member_holds(api, x) == []


@pytest.mark.parametrize("is_late", [False, True])
def test_hand_over_follows_the_shortened_deadline(api, port, basis, monkeypatch, is_late):
    x, sent = basis(2, later=300), allow_driver(port, monkeypatch)
    if is_late:
        shift(api, x, timedelta(seconds=31))
    until = limit_from_hold(api, x, 30)
    assert hand_over(api, x) == (None if is_late else x.id) and sent == ([] if is_late else [x.id])
    assert deadlines(api, x) == (until, until) and plan_times(api, x)[2] == until and unfinished(api, x) == 0
    assert details(api, x) == (["DEADLINE_PASSED"] if is_late else [])


def test_first_result_of_a_key_survives_the_shortened_deadline(api, basis):
    x, headers = basis(later=300), key()
    first = reply(api, x, x.a.rep, headers=headers)
    until = limit_from_hold(api, x, 30)
    assert close(api, x) == 0 and deadlines(api, x) == (until, until)
    before = times(api, x)
    assert reply(api, x, x.a.rep, headers=headers) == first and times(api, x) == before


def test_limit_at_the_hold_ends_right_after_it(api, basis):
    """한도가 확보한 시각까지 앞당겨져도 B는 그 바로 뒤까지만 줄인다. 손상이 아니라 마감이다."""
    x = basis(later=300)
    limit_from_hold(api, x, 0)
    assert close(api, x) == 1 and details(api, x) == ["DEADLINE_PASSED"] and exclusions(api, x) == 0
    assert deadlines(api, x) == (held_time(api, x) + timedelta(microseconds=1),) * 2


def test_reservation_that_dispatch_did_not_move_is_lost(api, port, basis, monkeypatch):
    """한도가 앞당겨졌는데 B가 살아 있다고만 하고 예약을 줄이지 않았다. 묻기 전에는 맞아 보여도 잠근 뒤에 다시 보면 틀리다."""
    x = basis(later=300)
    limit_from_hold(api, x, 30)
    asked = lose_hold(port, monkeypatch, answer=True)
    assert close(api, x) == 1 and asked == [x.id] and details(api, x) == ["HOLD_LOST"] and exclusions(api, x) == 0


@pytest.mark.parametrize("accepted", [0, 1])
def test_failed_decline_undoes_the_shortened_deadline_too(api, port, basis, monkeypatch, accepted):
    """거절하며 풀지 못하면 응답, 이력, 알림, 키와 함께 앞당긴 마감도 남지 않는다. 풀 수 있게 되면 한꺼번에 저장한다."""
    x, headers = basis(accepted, later=300), key()
    until = limit_from_hold(api, x, 30)

    def everything():
        return (held_state(api, x), times(api, x), saved_keys(api, x.b.rep),
                api.sql("select decision, replied_at, reply_receipt from offer_parties where proposal_id = %s order by call_id", x.id))

    async def release(conn, proposal_id, reason):
        """풀 근거를 찾지 못한 B는 아무것도 하지 않고 돌아온다."""
    before = everything()
    with monkeypatch.context() as patch:
        patch.setattr(port, "release", release)
        reply(api, x, x.b.rep, "DECLINED", 503, "DISPATCH_UNAVAILABLE", headers=headers)
    assert everything() == before and deadlines(api, x)[1] > until
    done = reply(api, x, x.b.rep, "DECLINED", headers=headers)
    assert (done["status"], done["close_reason"]) == ("CLOSED", "REP_REJECTED") and deadlines(api, x) == (until, until)
    assert holds(api, x) == 0 and exclusions(api, x) == 1 and closed_events(api, x.a, x.b) == [1, 1]
    assert reply(api, x, x.b.rep, "DECLINED", headers=headers) == done


def test_late_decline_still_closes_as_the_deadline(api, basis):
    """앞당겨진 마감이 이미 지났으면 거절보다 마감이 먼저다."""
    x = basis(1, later=300)
    shift(api, x, timedelta(seconds=31))
    limit_from_hold(api, x, 30)
    reply(api, x, x.b.rep, "DECLINED", 409, "PROPOSAL_EXPIRED")
    assert details(api, x) == ["DEADLINE_PASSED"] and exclusions(api, x) == 0 and "REP_DECLINED" not in kinds(api, x)


PLACE_ROWS = [f"select 1 from {table} {OF_ZONE} for update" for table in ("zones", "dispatch_pickup_policy")] + [
    "select 1 from bays where bay_id = (select bay_id from reservations where proposal_id = %s) for update",
    "select 1 from reservations where proposal_id = %s for update"]


@pytest.mark.parametrize("is_nested", [False, True])
@pytest.mark.parametrize("held", PLACE_ROWS)
def test_hand_over_does_not_wait_for_rows_dispatch_locks(api, port, basis, monkeypatch, held, is_nested):
    """구역, 정책, 칸, 예약은 B가 잠근다. 남이 쥐고 있으면 기다리지 않고 아무것도 바꾸지 않으며, 부른 쪽의 잠금 설정은 그대로다."""
    from matching import proposals
    x, sent, is_held = basis(2, later=300), allow_driver(port, monkeypatch), port.is_held
    until = limit_from_hold(api, x, 60)

    async def lock_first(conn, proposal_id):
        for query in PLACE_ROWS:
            await conn.execute(query, (proposal_id,))
        return await is_held(conn, proposal_id)
    monkeypatch.setattr(port, "is_held", lock_first)

    async def work(conn):
        if not is_nested:
            return await proposals.consume_next(conn, x.id), None
        async with conn.transaction():
            await conn.execute("set local lock_timeout = '7s'")
            done = await proposals.consume_next(conn, x.id)
            return done, (await (await conn.execute("show lock_timeout")).fetchone())[0]
    kept, before = "7s" if is_nested else None, (held_state(api, x), times(api, x))
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(held, (x.id,))
        with ThreadPoolExecutor(1) as pool:
            asked = pool.submit(run, api, work)
            try:
                assert asked.result(timeout=5) == (None, kept)
            finally:
                other.rollback()
    assert (held_state(api, x), times(api, x)) == before and sent == []
    assert run(api, work) == (x.id, kept) and sent == [x.id] and deadlines(api, x) == (until, until)
    assert run(api, work) == (None, kept) and sent == [x.id] and unfinished(api, x) == 0


def test_only_a_busy_lock_is_passed_over(api, port, basis, monkeypatch):
    """잠금을 기다리지 않은 것만 다음으로 미룬다. 다른 DB 오류는 그대로 나온다."""
    x = basis(2)

    async def request_driver(conn, proposal_id, version):
        await conn.execute("select 1 / 0")
    monkeypatch.setattr(port, "request_driver", request_driver)
    before = held_state(api, x), times(api, x)
    with pytest.raises(psycopg.errors.DivisionByZero):
        hand_over(api, x)
    assert (held_state(api, x), times(api, x)) == before


def drop_times(api, x, *names):
    """두 시각을 경로에 남기기 전에 만든 제안으로 되돌린다."""
    api.sql("update proposals set route_plan = route_plan - %s::text[] where proposal_id = %s", list(names), x.id)


@pytest.mark.parametrize("accepted", [0, 1, 2])
def test_old_plan_with_the_whole_basis_goes_on(api, port, basis, monkeypatch, accepted):
    """B의 근거가 모두 맞으면 그 두 시각으로 채우고 이어 간다."""
    x, sent = basis(accepted), allow_driver(port, monkeypatch)
    (held_at, rep_by), before = times(api, x)[1][0], deadlines(api, x)
    drop_times(api, x, "held_at", "respond_by")
    assert x.id not in due(api) and close(api, x) == 0 and deadlines(api, x) == before
    assert plan_times(api, x) == (held_at, rep_by, before[1])
    for call in (x.a, x.b)[accepted:]:
        reply(api, x, call.rep)
    assert hand_over(api, x) == x.id and sent == [x.id] and deadlines(api, x) == (before[1], before[1])


@pytest.mark.parametrize("accepted", [0, 2])
@pytest.mark.parametrize("damage", [
    f"delete from dispatch_events {ONE_HELD}", "delete from dispatch_context where proposal_id = %s",
    "update dispatch_context set held_at = held_at + interval '1 second' where proposal_id = %s",
    "update offer_parties set solo_est = solo_est + 1 where proposal_id = %s", "update calls set version = version + 1 where active_proposal_id = %s",
    "update reservations set expires_at = expires_at - interval '1 second' where proposal_id = %s",
    "update proposals set route_plan = route_plan - 'distance_meters' where proposal_id = %s",
    "update proposals set route_plan = route_plan - 'total_expires_at' where proposal_id = %s"])
def test_old_plan_with_any_damage_is_lost(api, port, basis, damage, accepted):
    x = basis(accepted)
    drop_times(api, x, "held_at", "respond_by")
    api.sql(damage, x.id)
    assert x.id in due(api) and close(api, x) == 1 and details(api, x) == ["HOLD_LOST"] and exclusions(api, x) == 0


@pytest.mark.parametrize("is_moved", [False, True])  # 옛 코드가 마감은 옮기고 까닭은 고치지 않았거나, 아직 아무도 보지 않았다
def test_old_plan_that_was_shortened_does_not_blame_the_representatives(api, basis, is_moved):
    x = basis(1, later=300)
    shift(api, x, timedelta(seconds=31))
    until = limit_from_hold(api, x, 30)
    drop_times(api, x, "held_at", "respond_by")
    if is_moved:
        for table, column in (("proposals", "expires_at"), ("reservations", "expires_at"), ("dispatch_context", "rep_by")):
            api.sql(f"update {table} set {column} = %s where proposal_id = %s", until, x.id)
    assert plan_of(api, x)["deadline_reason"] == "REP_TIMEOUT" and x.id in due(api)
    assert close(api, x) == 1 and details(api, x) == ["DEADLINE_PASSED"] and exclusions(api, x) == 0
    assert deadlines(api, x) == (until, until) and plan_times(api, x)[1:] == (until, until)


def test_unnamed_hand_over_takes_the_oldest_that_works(api, port, basis, monkeypatch, caplog):
    """제안을 지정하지 않으면 오래된 순으로 한 번씩 해 본다. 실패한 건은 그대로 남고 건마다 기록하며, 모두 실패하면 처음 오류를 낸다."""
    from matching import proposals
    api.sql("update dispatch_events set notified_at = now() where kind = 'DRIVER_SEARCH_REQUESTED' and notified_at is null")  # 다른 시험이 남긴 일
    first, second, third = (basis(2) for _ in range(3))
    broken, tried, given = {first.id, third.id}, [], []

    async def request_driver(conn, proposal_id, version, **supply):
        tried.append(proposal_id)
        given.append(supply)
        await conn.execute("insert into test_driver_rounds (proposal_id, version, round) values (%s, %s, 1)", (proposal_id, version))
        if proposal_id in broken:
            raise RuntimeError(f"{proposal_id} 010-1234-5678")
    monkeypatch.setattr(port, "request_driver", request_driver)

    def consume_any():
        return run(api, proposals.consume_next)

    def logged():
        """실패를 기록한 제안을 차례로 주고 비운다. 오류의 글은 회원의 정보가 섞일 수 있으므로 남지 않아야 한다."""
        lines = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error" and r.levelname == "ERROR"]
        assert "010-1234-5678" not in caplog.text and all("RuntimeError" in line for line in lines)
        caplog.clear()
        return [x.id for line in lines for x in (first, second, third) if x.id in line]
    before = [(held_state(api, x), times(api, x)) for x in (first, third)]
    assert consume_any() == second.id and tried == [first.id, second.id]
    assert logged() == [first.id]  # 뒤의 것을 넘겨 오류를 내지 않아도 앞의 실패는 기록에 남는다
    assert rounds(api, first) == [] and rounds(api, second) == [(1, 1)] and unfinished(api, second) == 0
    tried.clear()
    with pytest.raises(RuntimeError, match=first.id):
        consume_any()
    assert logged() == [first.id, third.id]
    assert tried == [first.id, third.id] and [(held_state(api, x), times(api, x)) for x in (first, third)] == before
    assert given == [{"supply": None}] * 4  # supply를 몰라도 빼지 않고 None으로 넘긴다
    tried.clear()
    given.clear()
    broken.discard(third.id)
    assert hand_over(api, third) == third.id and tried == [third.id] and given == [{}]  # 지정하면 그 건만 하고, 받지 않은 supply는 넘기지 않는다
    broken.clear()
    assert consume_any() == first.id and consume_any() is None and rounds(api, first) == [(1, 1)] and logged() == []
    assert given == [{}, {"supply": None}]


def test_unnamed_hand_over_without_a_supply_is_deferred(api, pair, dispatch, monkeypatch, caplog):
    """B는 supply를 꼭 받되 None이면 미룬다. 제안을 지정하지 않은 인계는 오류 없이 할 일을 남기고, supply가 생기면 한 번만 넘긴다."""
    from matching import proposals
    api.sql("update dispatch_events set notified_at = now() where kind = 'DRIVER_SEARCH_REQUESTED' and notified_at is null")  # 다른 시험이 남긴 일
    x, request = pair(), dispatch.request_driver
    reply(api, x, x.a.rep)
    reply(api, x, x.b.rep)

    async def request_driver(conn, proposal_id, version, *, supply):
        await request(conn, proposal_id, version, supply=supply)
        if supply is None:
            raise proposals.HandoffDeferred("ETA_UNKNOWN")
    monkeypatch.setattr(dispatch, "request_driver", request_driver)

    def everything():
        return held_state(api, x), deadlines(api, x), plan_of(api, x), rounds(api, x)
    before = everything()
    assert run(api, proposals.consume_next) is None and dispatch.supplies == [None]
    assert run(api, lambda conn: proposals.consume_next(conn, supply=None)) is None and dispatch.supplies == [None, None]
    assert everything() == before and unfinished(api, x) == 1
    assert [r for r in caplog.records if r.name == "uvicorn.error" and r.levelname == "ERROR"] == []  # 미룬 것은 실패가 아니다
    with pytest.raises(TypeError):  # 제안을 지정하고 supply를 빠뜨린 것은 전처럼 드러난다
        hand_over(api, x)
    assert everything() == before and dispatch.supplies == [None, None]

    def consume_any():
        return run(api, lambda conn: proposals.consume_next(conn, supply=SUPPLY))
    assert consume_any() == x.id and consume_any() is None
    assert len(dispatch.supplies) == 3 and dispatch.supplies[-1] is SUPPLY
    assert rounds(api, x) == [(1, 1)] and unfinished(api, x) == 0


def test_unnamed_hand_over_carries_the_same_supply(api, pair, dispatch, monkeypatch):
    """받은 supply를 제안마다 그대로 넘긴다. 미룬 건, 실패한 건, 남이 쥔 건은 할 일을 남기고 다음으로 넘어간다."""
    from matching import proposals
    api.sql("update dispatch_events set notified_at = now() where kind = 'DRIVER_SEARCH_REQUESTED' and notified_at is null")  # 다른 시험이 남긴 일
    postponed, failed, good, last = every = [pair() for _ in range(4)]
    for x in every:
        reply(api, x, x.a.rep)
        reply(api, x, x.b.rep)
    request, tried = dispatch.request_driver, []
    refused = {postponed.id: proposals.HandoffDeferred("ETA_UNKNOWN"), failed.id: RuntimeError("request_driver")}

    async def request_driver(conn, proposal_id, version, *, supply):
        tried.append(proposal_id)
        await request(conn, proposal_id, version, supply=supply)
        if proposal_id in refused:
            raise refused[proposal_id]
    monkeypatch.setattr(dispatch, "request_driver", request_driver)

    def consume_any():
        return run(api, lambda conn: proposals.consume_next(conn, supply=SUPPLY))

    def left():
        return [(traces(api, x), rounds(api, x), unfinished(api, x)) for x in (postponed, failed)]
    before = left()
    assert consume_any() == good.id and tried == [postponed.id, failed.id, good.id]
    assert left() == before and [unfinished(api, x) for x in every] == [1, 1, 0, 1] and rounds(api, last) == []
    assert consume_any() == last.id
    tried.clear()
    with pytest.raises(RuntimeError, match="request_driver"):
        consume_any()
    assert tried == [postponed.id, failed.id] and left() == before

    refused.clear()
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other, ThreadPoolExecutor(1) as pool:
        other.execute("select 1 from proposals where proposal_id = %s for update", (postponed.id,))
        asked = pool.submit(consume_any)
        try:
            assert asked.result(timeout=5) == failed.id
        finally:
            other.rollback()
    assert unfinished(api, postponed) == 1 and consume_any() == postponed.id and consume_any() is None
    assert [rounds(api, x) for x in every] == [[(1, 1)]] * 4 and all(supply is SUPPLY for supply in dispatch.supplies)


def test_unnamed_hand_over_tells_that_dispatch_is_not_ready(api, port, basis, monkeypatch):
    from matching import proposals
    api.sql("update dispatch_events set notified_at = now() where kind = 'DRIVER_SEARCH_REQUESTED' and notified_at is null")
    x, asked = basis(2), []

    async def request_driver(conn, proposal_id, version, *, supply):
        asked.append((proposal_id, supply))
        raise NotImplementedError
    monkeypatch.setattr(port, "request_driver", request_driver)
    before = held_state(api, x), times(api, x)
    with pytest.raises(NotImplementedError):
        run(api, proposals.consume_next)
    assert asked == [(x.id, None)] and (held_state(api, x), times(api, x)) == before and unfinished(api, x) == 1


# 아래는 동의한 상한을 넘은 견적, 시각만 남은 응답, 두 호출이 모두 취소된 옛 제안, B가 푼 뒤에 잠그는 할 일


def stop_clock(api, monkeypatch, x):
    """매칭이 보는 DB 시각을 제안의 마감 정각에 멈춘다."""
    from matching import repository
    at = deadlines(api, x)[0]

    async def db_now(conn):
        return at
    monkeypatch.setattr(repository, "db_now", db_now)


def pass_by(api, x, path):
    """정리, 조회, 응답, 인계 가운데 하나가 이 제안을 만난다."""
    if path == "consume":
        assert hand_over(api, x) is None
    elif path == "close":
        close(api, x)
    elif path == "reply":
        reply(api, x, x.b.rep, status=409, error="PROPOSAL_CLOSED")
    else:
        api("GET", f"/customer/calls/{x.b.id}/matching", x.b.rep.token)


@pytest.mark.parametrize("is_exact", [False, True])
@pytest.mark.parametrize("path, accepted", [("close", 0), ("close", 1), ("close", 2), ("view", 0), ("view", 2), ("reply", 1), ("consume", 2)])
def test_quote_above_the_agreed_cap_is_a_lost_hold(api, port, basis, monkeypatch, path, accepted, is_exact):
    """B의 REQUOTE와 같은 기준이다. 상한과 같은 견적은 괜찮고, 1원이라도 넘으면 B가 살아 있다고 해도 이어 가지 않는다."""
    x = basis(accepted)
    api.sql("update calls set agreed_cap = 10000 where call_id = %s", x.b.id)
    assert x.id not in due(api)
    api.sql("update calls set agreed_cap = 9999 where call_id = %s", x.b.id)
    asked = lose_hold(port, monkeypatch, answer=True)
    if is_exact:
        stop_clock(api, monkeypatch, x)
    assert x.id in due(api)
    pass_by(api, x, path)
    assert asked == [] and port.requested == 0
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


@pytest.mark.parametrize("when", ["BEFORE", "EXACT", "AFTER"])
@pytest.mark.parametrize("path", ["close", "view", "reply"])
def test_reply_time_without_an_answer_is_damage(api, pair, monkeypatch, path, when):
    """결정, 이력, 영수증 없이 응답 시각만 남았다. 답하지 않은 것으로 단정해 짝을 제외하지 않는다."""
    x = pair()
    api.sql("update offer_parties set replied_at = now() where proposal_id = %s and call_id = %s", x.id, x.b.id)
    assert x.id in due(api)
    if when == "AFTER":
        expire(api, x)
    elif when == "EXACT":
        stop_clock(api, monkeypatch, x)
    pass_by(api, x, path)
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]
    assert holds(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


def cancel_old(api, x):
    """두 시각을 남기기 전에 만든 제안의 두 호출이 모두 취소됐다. 칸은 아직 B가 이 제안의 것으로 쥐고 있다."""
    drop_times(api, x, "held_at", "respond_by")
    for call in (x.a, x.b):
        cancel(api, call)


@pytest.mark.parametrize("is_expired", [False, True])
@pytest.mark.parametrize("change", [None, "delete from dispatch_member_holds where proposal_id = %s", f"update zones set status = 'CLOSED' {OF_ZONE}"])
@pytest.mark.parametrize("path, accepted", [("close", 0), ("close", 1), ("close", 2), ("view", 0), ("view", 2), ("consume", 2)])
def test_old_hold_is_released_after_both_canceled(api, port, basis, path, accepted, change, is_expired):
    """소유자가 지워졌어도 B의 근거가 모두 맞으면 푼다. 회원 점유가 먼저 풀렸거나 그 뒤에 구역이 닫힌 것은 상관없다."""
    x = basis(accepted)
    port.is_strict = True
    cancel_old(api, x)
    if change:
        api.sql(change, x.id)
    if is_expired:
        expire(api, x)
    assert x.id in due(api)
    pass_by(api, x, path)
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"] and port.requested == 0
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and member_holds(api, x) == []
    assert owners(api, x.a, x.b) == [("CANCELED", None)] * 2 and closed_events(api, x.a, x.b) == [1, 1]
    before = held_state(api, x)
    assert close(api, x) == 0 and held_state(api, x) == before


@pytest.mark.parametrize("accepted", [0, 2])
@pytest.mark.parametrize("damage", [
    f"delete from dispatch_events {ONE_HELD}", "delete from dispatch_context where proposal_id = %s", "delete from reservations where proposal_id = %s",
    "update dispatch_context set held_at = held_at + interval '1 second' where proposal_id = %s",
    "update dispatch_context set snapshot = snapshot - 'route_plan' where proposal_id = %s",
    "update dispatch_jobs set result_body = '{}' where job_id = (select job_id from dispatch_context where proposal_id = %s)", *JOB_ROUTE_LOST,
    "update offer_parties set solo_est = solo_est + 1 where proposal_id = %s",
    "update reservations set expires_at = expires_at - interval '1 second' where proposal_id = %s"])
def test_old_canceled_proposal_with_a_doubtful_basis_is_left_alone(api, basis, damage, accepted):
    """근거가 하나라도 어긋나면 매칭이 쥐었던 것으로 보지 않는다. 동의까지 끝났으면 전처럼 남은 일만 끝낸다."""
    x = basis(accepted)
    cancel_old(api, x)
    api.sql(damage, x.id)
    before = held_state(api, x)[:3]
    assert accepted == 2 or x.id not in due(api)
    assert (close(api, x), close(api, x)) == (0, 0) and held_state(api, x)[:3] == before
    assert state(api, x) == ("DRIVER_PENDING" if accepted else "REP_PENDING", None) and unfinished(api, x) == 0


@pytest.mark.parametrize("case", ["FREE", "TAKEN", "SOLO", "HANDED_OVER"])
def test_old_proposal_that_is_not_ours_is_left_alone(api, port, basis, monkeypatch, case):
    """호출이 풀렸거나, 다른 제안의 것이거나, 한 일행뿐이거나, 이미 B에 넘겼으면 B의 근거가 온전해도 건드리지 않는다."""
    x = basis(2 if case == "HANDED_OVER" else 0)
    if case == "HANDED_OVER":
        allow_driver(port, monkeypatch)
        assert hand_over(api, x) == x.id
    if case in ("SOLO", "HANDED_OVER"):
        cancel_old(api, x)
        if case == "SOLO":  # 호출이 이 제안을 가리키는 동안에는 줄을 지울 수 없으므로 놓은 뒤에 지운다
            lose_canceled_offer(api, x, x.b)
    else:
        drop_times(api, x, "held_at", "respond_by")
        api.sql("update calls set status = 'REQUESTED', active_proposal_id = null where call_id = any(%s)", [x.a.id, x.b.id])
        if case == "TAKEN":
            make_proposal(api, x.a, x.b)
    before = held_state(api, x)
    assert x.id not in due(api) and close(api, x) == 0 and held_state(api, x) == before


JOB_ROWS = "from dispatch_events where proposal_id = %s and kind = 'DRIVER_SEARCH_REQUESTED' and notified_at is null"
UNASKED = ["CANCELED", "OLD", "ZONE", "CONSENT"]  # B에 점유를 묻지 않고 닫는 까닭


def spoil_agreed(api, x, damage):
    if damage == "OLD":
        cancel_old(api, x)
    elif damage == "CANCELED":
        cancel(api, x.a)
    elif damage == "CONSENT":
        api.sql("update offer_parties set replied_at = null where proposal_id = %s and call_id = %s", x.id, x.a.id)
    else:
        api.sql(f"update zones set status = 'CLOSED' {OF_ZONE}", x.id)


@pytest.mark.parametrize("path", ["consume", "close", "view"])
@pytest.mark.parametrize("damage", UNASKED)
def test_job_is_locked_only_after_dispatch_released(api, port, basis, monkeypatch, damage, path):
    """B가 푸는 동안에는 아무도 할 일을 쥐고 있지 않다. 먼저 쥐면 칸 다음에 할 일을 잠그는 순서와 엇갈린다."""
    x, release, free = basis(2), port.release, []
    spoil_agreed(api, x, damage)

    async def watch(conn, proposal_id, reason):
        await release(conn, proposal_id, reason)
        async with await connect(api) as other:
            cur = await other.execute(f"select 1 {JOB_ROWS} for update skip locked", (proposal_id,))
            free.append(len(await cur.fetchall()))
    monkeypatch.setattr(port, "release", watch)
    pass_by(api, x, path)
    assert free == [1] and state(api, x)[0] == "CLOSED" and holds(api, x) == unfinished(api, x) == 0


@pytest.mark.parametrize("path", ["consume", "close", "view"])
@pytest.mark.parametrize("damage", UNASKED)
@pytest.mark.parametrize("is_gone", [False, True])
def test_release_is_undone_when_the_job_cannot_be_locked(api, port, basis, monkeypatch, is_gone, damage, path):
    """B가 푼 뒤에 보니 할 일을 남이 쥐고 있거나 그사이 끝냈다. 푼 것, 상태, 알림까지 되돌리고, 풀리면 한 번만 닫는다."""
    x, release = basis(2), port.release
    spoil_agreed(api, x, damage)
    before = held_state(api, x), times(api, x)

    async def vanish(conn, proposal_id, reason):
        await release(conn, proposal_id, reason)
        async with await connect(api) as other:
            await other.execute(f"update dispatch_events set notified_at = now() where dispatch_event_id in (select dispatch_event_id {JOB_ROWS})",
                                (proposal_id,))
    if is_gone:
        with monkeypatch.context() as patch:
            patch.setattr(port, "release", vanish)
            pass_by(api, x, path)
        assert (held_state(api, x)[:3], times(api, x)) == (before[0][:3], before[1]) and unfinished(api, x) == 0
        return
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(f"select 1 {JOB_ROWS} for update", (x.id,))
        pass_by(api, x, path)
        assert (held_state(api, x), times(api, x)) == before
        other.rollback()
    pass_by(api, x, path)
    assert state(api, x)[0] == "CLOSED" and holds(api, x) == unfinished(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


@pytest.mark.parametrize("damage", UNASKED)
def test_hand_over_does_not_wait_for_the_release(api, port, basis, damage):
    """점유를 묻지 않고 닫을 때도 B가 풀 칸을 남이 쥐고 있으면 기다리지 않고 모두 되돌린다."""
    x = basis(2)
    spoil_agreed(api, x, damage)
    before = held_state(api, x), times(api, x)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other, ThreadPoolExecutor(1) as pool:
        other.execute("select 1 from reservations where proposal_id = %s for update", (x.id,))
        asked = pool.submit(hand_over, api, x)
        try:
            assert asked.result(timeout=5) is None
        finally:
            other.rollback()
    assert (held_state(api, x), times(api, x)) == before
    assert hand_over(api, x) is None and state(api, x)[0] == "CLOSED" and unfinished(api, x) == 0


# 아래는 작업의 경로에서 사라진 항목, 다른 차를 탄 회원, 전원이 동의한 뒤 손상된 응답


@pytest.mark.parametrize("accepted", [0, 1])
@pytest.mark.parametrize("damage", JOB_ROUTE_LOST)
def test_lost_job_route_is_not_a_timeout_on_the_deadline(api, port, basis, monkeypatch, damage, accepted):
    """마감 정각에 처음 봐도 대표 탓으로 보지 않는다."""
    x = basis(accepted)
    api.sql(damage, x.id)
    asked = lose_hold(port, monkeypatch, answer=True)
    stop_clock(api, monkeypatch, x)
    assert close(api, x) == 1 and asked == [] and details(api, x) == ["HOLD_LOST"] and holds(api, x) == exclusions(api, x) == 0


def ride_elsewhere(api, who):
    """who가 다른 호출의 차를 탔다(BOARDED). 그 운행과 참여자의 ID를 준다."""
    from core.pin import boarding_pin
    call, driver = test_boarding.make_call(api, 1), make_shift(api)
    trip, (seat,) = test_boarding.assign(api, call, driver), call.people
    seen = test_boarding.board(api, SimpleNamespace(driver=driver, call=call, trip=trip, pin=boarding_pin(trip.pin_ref)), [seat])
    assert [p["status"] for p in seen["passengers"]] == ["BOARDED"]
    api.sql("update party_members set member_id = %s where participant_id = %s", who.id, seat.participant)
    return trip.id, seat.participant


@pytest.mark.parametrize("is_exact", [False, True])
@pytest.mark.parametrize("path, accepted", [("close", 0), ("close", 1), ("close", 2), ("view", 0), ("view", 2), ("reply", 1), ("consume", 2)])
def test_member_riding_another_car_is_a_lost_hold(api, port, basis, monkeypatch, path, accepted, is_exact):
    """확보한 뒤 b가 다른 차를 탔다. B가 확보할 때와 같은 기준으로 막고, 마감 정각이어도 짝을 제외하지 않는다."""
    x = basis(accepted)
    assert x.id not in due(api)
    ride_elsewhere(api, x.b.rep)
    asked = lose_hold(port, monkeypatch, answer=True)
    if is_exact:
        stop_clock(api, monkeypatch, x)
    assert x.id in due(api)
    pass_by(api, x, path)
    assert asked == [] and port.requested == 0
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["HOLD_LOST"]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


@pytest.mark.parametrize("ended", ["ALIGHTED", "COMPLETED", "LEFT"])
def test_member_whose_other_ride_is_over_goes_on(api, port, basis, monkeypatch, ended):
    x, sent = basis(2), allow_driver(port, monkeypatch)
    trip, participant = ride_elsewhere(api, x.b.rep)
    assert x.id in due(api)
    if ended == "ALIGHTED":
        api.sql("update trip_passengers set status = 'ALIGHTED' where participant_id = %s", participant)
    elif ended == "COMPLETED":
        api.sql("update trips set status = 'COMPLETED' where trip_id = %s", trip)
    else:
        api.sql("update trip_parties set left_at = now() where trip_id = %s", trip)
    assert x.id not in due(api) and hand_over(api, x) == x.id and sent == [x.id]


@pytest.mark.parametrize("is_canceled", [False, True])
@pytest.mark.parametrize("lost", ["TIME", "ALL"])
def test_lost_consent_is_closed_without_asking_dispatch(api, port, basis, monkeypatch, lost, is_canceled):
    """전원이 동의한 뒤 a의 응답 시각이나 응답 전부가 사라졌다. 할 일을 남이 쥐고 있으면 아무것도 남기지 않고, 풀리면 묻지 않고 닫는다."""
    x = basis(2, later=300)
    limit_from_hold(api, x, 60)
    if lost == "TIME":
        spoil_agreed(api, x, "CONSENT")
    else:
        api.sql("update offer_parties set decision = null, replied_at = null, reply_receipt = null where proposal_id = %s and call_id = %s", x.id, x.a.id)
        api.sql("delete from dispatch_events where proposal_id = %s and call_id = %s and kind = 'REP_ACCEPTED'", x.id, x.a.id)
    if is_canceled:
        cancel(api, x.b)
    asked, before = lose_hold(port, monkeypatch, answer=True), (held_state(api, x), times(api, x))
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(f"select 1 {JOB_ROWS} for update", (x.id,))
        assert hand_over(api, x) is None and close(api, x) == 0
        assert (held_state(api, x), times(api, x)) == before
        other.rollback()
    assert hand_over(api, x) is None and asked == [] and port.requested == 0
    assert details(api, x) == ["CALL_CANCELED" if is_canceled else "OFFER_INVALID"]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


def spoil_answer(api, x, call, damage):
    if damage == "HISTORY":  # 수락한 기록은 온전한데 같은 version에 거절한 이력도 있다
        add(api, "dispatch_events", proposal_id=x.id, call_id=call.id, kind="REP_DECLINED", actor="CUSTOMER", version=1)
    else:
        column = {"RECEIPT": "reply_receipt", "TIME": "replied_at"}[damage]
        api.sql(f"update offer_parties set {column} = null where proposal_id = %s and call_id = %s", x.id, call.id)


def test_contradicting_history_is_not_a_success(api, pair):
    """수락한 영수증이 있어도 같은 version에 거절한 이력이 있으면 새 키에 성공이라고 답하지 않는다. 같은 키에는 처음 결과를 준다."""
    x, headers = pair(), key()
    first = reply(api, x, x.a.rep, headers=headers)
    spoil_answer(api, x, x.a, "HISTORY")
    for _ in range(2):
        reply(api, x, x.a.rep, status=409, error="PROPOSAL_ALREADY_RESPONDED")
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"] and exclusions(api, x) == 0
    before = traces(api, x)
    assert reply(api, x, x.a.rep, headers=headers) == first and traces(api, x) == before


@pytest.mark.parametrize("is_handed_over", [False, True])
@pytest.mark.parametrize("damage", ["HISTORY", "RECEIPT", "TIME"])
def test_damaged_answer_of_the_other_party_is_not_a_full_consent(api, pair, damage, is_handed_over):
    """b의 기록은 온전하므로 b의 응답은 그대로 주지만, a의 기록이 손상됐으므로 모두 수락했다고 하지 않는다."""
    x, headers = pair(), key()
    reply(api, x, x.a.rep)
    second = reply(api, x, x.b.rep, headers=headers)
    assert second["is_all_accepted"] is True and reply(api, x, x.b.rep) == second
    if is_handed_over:
        assert consume(api, x) == x.id
    spoil_answer(api, x, x.a, damage)
    again = reply(api, x, x.b.rep)
    assert (again["decision"], again["replied_at"], again["is_all_accepted"]) == ("ACCEPTED", second["replied_at"], False)
    assert again["status"] == state(api, x)[0] == ("DRIVER_PENDING" if is_handed_over else "CLOSED")
    before = traces(api, x)
    reply(api, x, x.a.rep, status=409, error="PROPOSAL_ALREADY_RESPONDED")
    assert reply(api, x, x.b.rep, headers=headers) == second and traces(api, x) == before


# 아래는 B가 읽을 수 없는 승차 시각과, B가 점유를 확인한 바로 뒤에 드러난 손상


def write_pickup(api, x, where, text):
    """대표에게 보인 승차 시각의 표기만 바꾼다. shown은 B의 근거, plan은 제안의 경로, both는 둘 다다."""
    if where != "plan":
        snap(api, x, json.dumps(text), "shown", "pickup_at")
    if where != "shown":
        api.sql("update proposals set route_plan = jsonb_set(route_plan, '{pickup_at}', %s::jsonb) where proposal_id = %s", json.dumps(text), x.id)


@pytest.mark.parametrize("when", ["BEFORE", "EXACT", "AFTER"])
@pytest.mark.parametrize("accepted", [0, 1, 2])
@pytest.mark.parametrize("where", ["shown", "plan", "both"])
def test_pickup_time_is_read_the_way_dispatch_reads_it(api, port, basis, monkeypatch, where, accepted, when):
    """날짜와 시각 사이가 T가 아니라 X면 B는 후보를 읽지 못한다. 마감 정각이어도 대표 탓이 아니다. 같은 순간을 +09:00로 적은 것(both)은 멀쩡하다."""
    x, is_lost = basis(accepted), where != "both"
    at = datetime.fromisoformat(plan_of(api, x)["pickup_at"])
    write_pickup(api, x, where, at.strftime("%Y-%m-%dX%H:%M:%SZ") if is_lost else at.astimezone(timezone(timedelta(hours=9))).isoformat())
    assert (x.id in due(api)) == is_lost
    asked = lose_hold(port, monkeypatch, answer=True)
    if when == "AFTER":
        expire(api, x)
    elif when == "EXACT":
        stop_clock(api, monkeypatch, x)
    is_closed = is_lost or when != "BEFORE"
    assert close(api, x) == is_closed and asked == ([] if is_lost else [x.id])
    is_timeout = is_closed and not is_lost and accepted < 2
    reason = "HOLD_LOST" if is_lost else "REP_TIMEOUT" if is_timeout else "DEADLINE_PASSED"
    assert details(api, x) == ([reason] if is_closed else []) and exclusions(api, x) == is_timeout and holds(api, x) == (not is_closed)


# B가 확인한 뒤에 드러나는 것과 그때 남길 상세 사유. LOST는 B가 점유를 잃었다고 답한 것이다
FOUND_AFTER_HELD = {"TIME": "OFFER_INVALID", "ZONE": "HOLD_LOST", "SHOWN": "HOLD_LOST", "LOST": "HOLD_LOST"}


def spoil_after_held(api, port, monkeypatch, spot, x, damage):
    """B가 점유를 확인한 바로 뒤에 같은 트랜잭션에서 근거를 바꾼다. 물어본 제안을 차례로 준다."""
    is_held, asked, other_zone = port.is_held, [], make_zone(api, spot.lat + 0.0005)[0]
    change = {"TIME": ("update offer_parties set replied_at = null where proposal_id = %s and call_id = %s", (x.id, x.a.id)),
              "ZONE": ("update call_conditions set zone_id = %s where call_id = %s", (other_zone, x.a.id)),
              "SHOWN": ("update dispatch_context set snapshot = jsonb_set(snapshot, '{shown,pickup_at}',"
                        " to_jsonb(replace(snapshot #>> '{shown,pickup_at}', 'T', 'X'))) where proposal_id = %s", (x.id,))}

    async def spoiled(conn, proposal_id):
        asked.append(proposal_id)
        answer = await is_held(conn, proposal_id)
        if damage == "LOST":
            return False
        await conn.execute(*change[damage])
        return answer
    monkeypatch.setattr(port, "is_held", spoiled)
    return asked


@pytest.mark.parametrize("path", ["consume", "close", "view"])
@pytest.mark.parametrize("damage", FOUND_AFTER_HELD)
def test_job_is_not_locked_before_the_release_when_the_check_finds_damage(api, port, basis, spot, monkeypatch, damage, path):
    """B에 물은 뒤에 끝난 것이 드러나도, 묻지 않고 닫을 때처럼 B가 푼 다음에 할 일을 잠근다."""
    x, release, free = basis(2), port.release, []
    asked = spoil_after_held(api, port, monkeypatch, spot, x, damage)

    async def watch(conn, proposal_id, reason):
        await release(conn, proposal_id, reason)
        async with await connect(api) as other:
            cur = await other.execute(f"select 1 {JOB_ROWS} for update skip locked", (proposal_id,))
            free.append(len(await cur.fetchall()))
    monkeypatch.setattr(port, "release", watch)
    pass_by(api, x, path)
    assert asked == [x.id] and free == [1] and port.requested == 0
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == [FOUND_AFTER_HELD[damage]]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


@pytest.mark.parametrize("path", ["consume", "close", "view", "reply"])
@pytest.mark.parametrize("damage", FOUND_AFTER_HELD)
def test_damage_found_by_the_check_leaves_nothing_when_the_job_is_busy(api, port, basis, spot, monkeypatch, damage, path):
    """B가 푼 뒤에 할 일을 잠그지 못하면 앞당긴 마감과 푼 것까지 모두 되돌린다. 놓아주면 한 번만 닫는다."""
    x = basis(2, later=300)
    limit_from_hold(api, x, 60)  # B가 확인하며 줄일 마감이 있다
    spoil_after_held(api, port, monkeypatch, spot, x, damage)

    def everything():
        return (held_state(api, x), times(api, x), api.sql("select snapshot from dispatch_context where proposal_id = %s", x.id),
                api.sql("select o.replied_at, k.zone_id from offer_parties o join call_conditions k using (call_id) where o.proposal_id = %s order by o.call_id", x.id))

    def meet(status):
        if path == "reply":  # 새 키로 같은 답을 다시 보냈다
            assert reply(api, x, x.b.rep)["status"] == status
        else:
            pass_by(api, x, path)
    before = everything()
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(f"select 1 {JOB_ROWS} for update", (x.id,))
        meet("DRIVER_PENDING")
        assert everything() == before and port.requested == 0
        other.rollback()
    meet("CLOSED")
    assert details(api, x) == [FOUND_AFTER_HELD[damage]] and port.requested == 0
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


def test_sound_hold_is_checked_then_the_job_is_locked_then_handed_over_once(api, port, basis, monkeypatch):
    from matching import repository
    x, steps = basis(2), []

    def follow(target, name, act):
        async def noted(*args):
            steps.append(name)
            return await act(*args)
        monkeypatch.setattr(target, name, noted)

    async def request_driver(conn, proposal_id, version):
        """기사 요청을 받아 준다."""
    follow(port, "is_held", port.is_held)
    follow(repository, "lock_handoffs", repository.lock_handoffs)
    follow(port, "request_driver", request_driver)
    assert (hand_over(api, x), hand_over(api, x)) == (x.id, None)
    assert steps == ["is_held", "lock_handoffs", "request_driver"] and unfinished(api, x) == 0 and holds(api, x) == 1
    assert state(api, x) == ("DRIVER_PENDING", None) and details(api, x) == []


# 아래는 HELD 이력을 한 번에 모으는 전체 정리와, 제안이나 호출을 지정한 확인


def test_sweep_reads_the_same_held_history_as_a_single_check(api, spot, basis, monkeypatch):
    """이력이 온전하거나, 겹치거나, 제안에 없는 호출의 것이 섞이거나, 빠진 제안이 함께 있어도 서로 섞이지 않고 한 건씩 볼 때와 같다."""
    from matching import repository
    sound, twice, stray, lost = (basis(2) for _ in range(4))  # 확인하는 동안 대표 마감이 지나지 않게 모두 동의해 둔다
    canceled, outsider = basis(), pool_call(api, spot)

    def without_basis():
        a, b = pool_call(api, spot), pool_call(api, spot, east=0.06)
        return SimpleNamespace(a=a, b=b, id=make_proposal(api, a, b, left=4).id)
    bare, old = without_basis(), without_basis()  # 둘 다 확보 근거가 없고, old에만 한 호출의 HELD 이력이 남아 있다

    def add_held(x, call):
        add(api, "dispatch_events", proposal_id=x.id, call_id=call.id, kind="HELD", actor="SYSTEM", version=1,
            created_at=api.sql("select coalesce((select held_at from dispatch_context where proposal_id = %s), now())", x.id)[0][0])
    add_held(twice, twice.a)
    add_held(stray, outsider)
    add_held(old, old.a)
    api.sql("delete from dispatch_events where proposal_id = %s and call_id = %s and kind = 'HELD'", lost.id, lost.a.id)
    cancel_old(api, canceled)
    every = {x.id: x for x in (sound, twice, stray, lost, canceled, bare, old)}
    calls = {x.id: sorted(c.id for c in found) for x, found in (
        (sound, [sound.a, sound.b]), (twice, [twice.a, twice.a, twice.b]), (stray, [stray.a, stray.b, outsider]), (lost, [lost.b]),
        (canceled, [canceled.a, canceled.b]), (bare, []), (old, [old.a]))}

    def read(*scope):
        """제안마다 (ID, HELD 이력, 판정). 같은 제안이 두 줄로 늘면 두 번 나온다."""
        rows = run(api, lambda conn: repository.read_basis(conn, *scope))
        return sorted((e.proposal_id, sorted(e.held_events), repository.judge_basis(e)) for e in rows if e.proposal_id in every)
    together = read()
    assert {found: [call for call, _ in events] for found, events, _ in together} == calls and len(together) == len(every)
    assert {found: flaw for found, _, flaw in together} == {
        **dict.fromkeys((twice.id, stray.id, lost.id, canceled.id), "DAMAGED"), sound.id: None, bare.id: None, old.id: "UNREADABLE"}
    for one in together:
        assert read(one[0]) == read(None, every[one[0]].a.id) == [one]

    def ended(*scope):
        return run(api, lambda conn: repository.ended_proposals(conn, *scope))
    broken = {twice.id, stray.id, lost.id, canceled.id, old.id}
    swept = due(api)
    assert broken == every.keys() & set(swept)
    # DB의 기본 설정으로 읽어도 고른 것과 순서가 모두 같다. 다른 시험이 남긴 제안은 두 조회 사이에 마감이 지날 수 있어 여기서 만든 것만 본다
    assert [i for i in ended(None, None, 100000) if i in every] == [i for i in swept if i in every]
    for x in every.values():
        assert ended(x.id, None, 1) == ended(None, x.a.id, 1) == ([x.id] if x.id in broken else [])

    async def nothing(*args):
        return []
    monkeypatch.setattr(repository, "read_basis", nothing)  # 첫 SQL만 본다. 근거 없이 HELD 이력만 남은 제안은 대표를 확인할 수 없다
    assert every.keys() & set(due(api)) == {old.id}
    assert [x.id for x in every.values() if ended(x.id, None, 1)] == [old.id]


# 아래는 B가 호출을 취소하며 부르는 cancel_pending


def cancel_pending(api, x, call):
    """B처럼 배차 공통 잠금을 얻은 트랜잭션 안에서 부른다. 결과와 넘긴 취소 내용을 준다."""
    from dispatch.repository import lock
    from matching import proposals
    canceled = SimpleNamespace(call_id=call.id, reason="CUSTOMER_CANCELED", detail="CHANGED_PLANS", at=datetime.now(timezone.utc))

    async def work(conn):
        async with conn.transaction():
            await lock(conn)
            return await proposals.cancel_pending(conn, x.id, canceled)
    return run(api, work), canceled


def accept_cancel(port, monkeypatch):
    """B의 release가 취소도 받게 한다. 취소한 호출은 CANCELED로 끝내고 나머지는 전처럼 푼다. 받은 것을 차례로 준다."""
    release, given = port.release, []

    async def release_canceled(conn, proposal_id, reason, **kw):
        given.append((proposal_id, reason, kw))
        if kw:
            await conn.execute("update calls set status = 'CANCELED', active_proposal_id = null where call_id = %s and active_proposal_id = %s",
                               (kw["canceled"].call_id, proposal_id))
        await release(conn, proposal_id, reason)
    monkeypatch.setattr(port, "release", release_canceled)
    return given


@pytest.mark.parametrize("is_first", [True, False])
@pytest.mark.parametrize("accepted", [0, 1, 2])
def test_cancel_before_the_hand_over_closes_at_once(api, port, basis, monkeypatch, accepted, is_first):
    """점유를 묻지 않고 닫으며, 받은 취소 내용을 B에 그대로 넘긴다. 남은 일행은 다시 상대를 찾는다."""
    x = basis(accepted)
    gone, left = (x.a, x.b) if is_first else (x.b, x.a)
    given, asked = accept_cancel(port, monkeypatch), lose_hold(port, monkeypatch)
    is_closed, canceled = cancel_pending(api, x, gone)
    assert is_closed is True and asked == []
    (released, reason, kw), = given
    assert (released, reason, list(kw)) == (x.id, "CALL_CANCELED", ["canceled"]) and kw["canceled"] is canceled
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"]
    assert owners(api, gone, left) == [("CANCELED", None), ("REQUESTED", None)] and closed_events(api, x.a, x.b) == [1, 1]
    assert holds(api, x) == unfinished(api, x) == exclusions(api, x) == 0 and member_holds(api, x) == []
    before = held_state(api, x)
    assert cancel_pending(api, x, gone)[0] is False and hand_over(api, x) is None
    assert held_state(api, x) == before and len(given) == 1 and port.requested == 0


@pytest.mark.parametrize("case", ["HANDED_OVER", "OLD_JOB", "CONFIRMED", "OTHER_CALL", "MOVED"])
def test_cancel_leaves_what_is_not_ours(api, spot, port, basis, monkeypatch, case):
    """이미 넘겼거나, 옛 version의 일만 남았거나, 확정됐거나, 이 제안이 쥔 호출이 아니면 아무것도 바꾸지 않고 B에 맡긴다."""
    x = basis(0 if case in ("OTHER_CALL", "MOVED") else 2)
    call, targets = x.a, [x]
    if case == "HANDED_OVER":
        allow_driver(port, monkeypatch)
        assert hand_over(api, x) == x.id
    elif case == "OLD_JOB":
        api.sql("update proposals set version = 2 where proposal_id = %s", x.id)
    elif case == "CONFIRMED":
        api.sql("update proposals set status = 'CONFIRMED', shift_id = %s where proposal_id = %s", make_shift(api).shift, x.id)
        api.sql("update calls set status = 'CONFIRMED', active_proposal_id = null where call_id = any(%s)", [x.a.id, x.b.id])
    elif case == "OTHER_CALL":
        call = pool_call(api, spot)
    else:  # a는 B의 단독 제안으로 갔다. 옛 제안도 새 제안도 매칭이 취소할 것이 아니다
        targets.append(make_proposal(api, x.a))
    given, asked = accept_cancel(port, monkeypatch), lose_hold(port, monkeypatch)

    def everything():
        return held_state(api, x), times(api, x), call_rows(api, x.a, x.b, call), [(state(api, y), kinds(api, y), holds(api, y)) for y in targets]
    before = everything()
    assert [cancel_pending(api, y, call)[0] for y in targets] == [False] * len(targets)
    assert given == asked == [] and everything() == before


def test_cancel_is_undone_when_the_job_is_busy(api, port, basis, monkeypatch):
    """B가 푼 뒤에 보니 할 일을 남이 쥐고 있다. 푼 것과 취소까지 모두 되돌리고, 놓아주면 한 번만 닫는다."""
    x = basis(2, later=300)
    limit_from_hold(api, x, 60)  # 점유를 물었으면 B가 줄였을 마감이 있다
    given, before = accept_cancel(port, monkeypatch), (held_state(api, x), times(api, x))
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(f"select 1 {JOB_ROWS} for update", (x.id,))
        assert cancel_pending(api, x, x.a)[0] is False and len(given) == 1
        assert (held_state(api, x), times(api, x)) == before
        other.rollback()
    assert cancel_pending(api, x, x.a)[0] is True and len(given) == 2
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and holds(api, x) == unfinished(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


@pytest.mark.parametrize("accepted", [0, 2])
@pytest.mark.parametrize("case", ["release", "event"])
def test_failed_cancel_rolls_back_as_a_whole(api, port, basis, monkeypatch, case, accepted):
    x = basis(accepted)
    accept_cancel(port, monkeypatch)
    before = held_state(api, x), times(api, x)
    with monkeypatch.context() as patch:
        if case == "release":
            patch.setattr(port, "is_broken", True)
        else:
            fail_event(patch, 2)
        with pytest.raises(RuntimeError, match="release" if case == "release" else "outbox"):
            cancel_pending(api, x, x.a)
    assert (held_state(api, x), times(api, x)) == before
    assert cancel_pending(api, x, x.a)[0] is True and state(api, x) == ("CLOSED", "CALL_CANCELED")


def test_cancel_locks_in_the_shared_order(api, port, basis, monkeypatch):
    """배차 공통 잠금 → 호출과 제안 → B가 푸는 칸 → 할 일. 점유는 묻지 않는다."""
    from matching import proposals, repository
    x, steps = basis(2), []
    accept_cancel(port, monkeypatch)

    def follow(target, name):
        act = getattr(target, name)

        async def noted(*args, **kw):
            steps.append(name)
            return await act(*args, **kw)
        monkeypatch.setattr(target, name, noted)
    for target, name in ((proposals, "lock_dispatch"), (repository, "lock_calls"), (repository, "lock_proposal"), (port, "is_held"),
                         (port, "release"), (repository, "lock_handoffs")):
        follow(target, name)
    assert cancel_pending(api, x, x.a)[0] is True
    assert steps == ["lock_dispatch", "lock_proposal", "lock_calls", "release", "lock_handoffs"]


# 아래는 조회가 남의 잠금을 만났을 때: 멀쩡한 제안의 확인은 거르고, 이미 정리해야 하는 제안은 기다려 정리한다


COMMON_LOCK = "select pg_advisory_xact_lock(2, 1) where %s <> ''"
VIEWS = ["proposal", "matching", "dispatch"]


def look(api, x, path, status=200, error=None):
    """b의 대표가 조회한다. 부를 때마다 달라지는 초는 뺀다."""
    url = f"/customer/dispatch-proposals/{x.id}" if path == "proposal" else f"/customer/calls/{x.b.id}/{path}"
    seen = api("GET", url, x.b.rep.token, status, error)
    return seen and {name: value for name, value in seen.items() if name not in ("elapsed_seconds", "remaining_seconds")}


@pytest.mark.parametrize("path", VIEWS)
@pytest.mark.parametrize("accepted", [0, 2])
@pytest.mark.parametrize("held", [COMMON_LOCK, *PLACE_ROWS])
def test_view_of_a_sound_proposal_does_not_wait(api, port, basis, monkeypatch, held, accepted, path):
    """배차 공통 잠금이나 B가 잠글 줄을 남이 쥐고 있어도 바로 같은 내용을 주고 아무것도 쓰지 않는다. 놓아주면 다시 B에 묻는다."""
    x, is_held, asked = basis(accepted, later=300), port.is_held, []

    async def lock_first(conn, proposal_id):
        asked.append(proposal_id)
        for query in PLACE_ROWS:
            await conn.execute(query, (proposal_id,))
        return await is_held(conn, proposal_id)
    monkeypatch.setattr(port, "is_held", lock_first)
    usual = look(api, x, path)
    assert asked == [x.id] and x.id not in due(api)
    before = held_state(api, x), times(api, x)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other, ThreadPoolExecutor(1) as pool:
        other.execute(held, (x.id,))
        seen = pool.submit(look, api, x, path)
        try:
            assert seen.result(timeout=5) == usual
        finally:
            other.rollback()
    assert (held_state(api, x), times(api, x)) == before
    asked.clear()
    assert look(api, x, path) == usual and asked == [x.id]


@pytest.mark.parametrize("path", VIEWS)
@pytest.mark.parametrize("damage, detail", [("EXPIRED", ["REP_TIMEOUT"]), ("ZONE", ["HOLD_LOST"]), ("SHORTENED", [])])
@pytest.mark.parametrize("held", [COMMON_LOCK, "select 1 from reservations where proposal_id = %s for update"])
def test_view_still_waits_to_repair_a_known_broken_proposal(api, basis, held, damage, detail, path):
    x, until = basis(later=300), None
    if damage == "EXPIRED":
        expire(api, x)
    elif damage == "ZONE":
        api.sql(f"update zones set status = 'CLOSED' {OF_ZONE}", x.id)
    else:
        until = limit_from_hold(api, x, 30)
    assert x.id in due(api)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other, ThreadPoolExecutor(1) as pool:
        other.execute(held, (x.id,))
        seen = pool.submit(look, api, x, path)
        try:
            with pytest.raises(TimeoutError):
                seen.result(timeout=1)
        finally:
            other.rollback()
        seen.result(timeout=10)
    assert details(api, x) == detail and x.id not in due(api)
    if until:  # 마감만 앞당겨졌으면 닫지 않고 옮긴다
        assert state(api, x) == ("REP_PENDING", None) and deadlines(api, x) == (until, until)
    else:
        assert state(api, x)[0] == "CLOSED" and holds(api, x) == 0 and closed_events(api, x.a, x.b) == [1, 1]


@pytest.mark.parametrize("path", VIEWS)
def test_view_passes_over_only_a_busy_lock(api, port, basis, monkeypatch, path):
    """잠금이 아닌 DB 오류는 멀쩡해 보이는 제안을 확인하다 났어도 전처럼 드러난다."""
    x = basis()

    async def is_held(conn, proposal_id):
        await conn.execute("select 1 / 0")
    monkeypatch.setattr(port, "is_held", is_held)
    before = held_state(api, x), times(api, x)
    look(api, x, path, 500, "INTERNAL_SERVER_ERROR")
    assert (held_state(api, x), times(api, x)) == before


def test_view_check_gives_back_the_lock_timeout(api, port, basis, monkeypatch):
    """확인을 거르든 마치든 부른 쪽의 잠금 설정은 그대로다. 확인하다 잃은 것이 드러나면 B가 푸는 일은 그 설정대로 기다린다."""
    from matching import proposals
    x, release, waits = basis(later=300), port.release, []

    async def lock_timeout(conn):
        return (await (await conn.execute("show lock_timeout")).fetchone())[0]

    async def work(conn):
        async with conn.transaction():
            await conn.execute("set local lock_timeout = '7s'")
            return await proposals.close_expired(conn, proposal_id=x.id, is_view=True), await lock_timeout(conn)

    async def watch(conn, proposal_id, reason):
        waits.append(await lock_timeout(conn))
        await release(conn, proposal_id, reason)
    monkeypatch.setattr(port, "release", watch)
    before = held_state(api, x), times(api, x)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute("select 1 from reservations where proposal_id = %s for update", (x.id,))
        assert run(api, work) == (0, "7s")
        other.rollback()
    assert run(api, work) == (0, "7s") and (held_state(api, x), times(api, x)) == before and waits == []
    lose_hold(port, monkeypatch)
    assert run(api, work) == (1, "7s") and waits == ["7s"] and details(api, x) == ["HOLD_LOST"]


@pytest.mark.parametrize("busy, accepted", [("PARTY", 0), ("HANDOFF", 2)])
def test_view_check_gives_back_the_locks_when_a_row_is_busy(api, port, basis, monkeypatch, busy, accepted):
    """a의 일행이나 지금 version의 할 일을 남이 쥐고 있어 확인을 걸렀으면, 먼저 얻은 잠금을 부른 쪽의 트랜잭션이 끝나기 전에 놓는다.

    할 일은 B가 점유를 멀쩡하다고 확인한 뒤에 잠근다. 끝까지 확인한 제안의 잠금은 전처럼 부른 쪽의 트랜잭션이 끝날 때까지 쥔다.
    """
    from matching import proposals
    x, is_held, asked = basis(accepted, later=300), port.is_held, []
    held, value = {"PARTY": ("select 1 from parties where party_id = (select party_id from calls where call_id = %s) for update", x.a.id),
                   "HANDOFF": (f"select 1 {JOB_ROWS} for update", x.id)}[busy]

    async def noted(conn, proposal_id):
        asked.append((proposal_id, await is_held(conn, proposal_id)))
        return asked[-1][1]
    monkeypatch.setattr(port, "is_held", noted)
    assert x.id not in due(api)  # 이미 정리해야 하는 제안이면 기다리는 길로 간다
    before = held_state(api, x), times(api, x)

    async def work(conn):
        async with conn.transaction():
            await conn.execute("set local lock_timeout = '7s'")
            closed = await proposals.close_expired(conn, proposal_id=x.id, is_view=True)
            kept = (await (await conn.execute("show lock_timeout")).fetchone())[0]
            async with await connect(api) as contender:  # 바깥 트랜잭션은 아직 열려 있다
                is_free = (await (await contender.execute("select pg_try_advisory_xact_lock(2, 1)")).fetchone())[0]
                rows = []
                for query in ("select call_id from calls where active_proposal_id = %s", "select proposal_id from proposals where proposal_id = %s",
                              "select proposal_id from reservations where proposal_id = %s"):
                    cur = await contender.execute(f"{query} for update skip locked", (x.id,))
                    rows.append({found for found, in await cur.fetchall()})
                return closed, kept, is_free, rows
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(held, (value,))
        assert run(api, work) == (0, "7s", True, [{x.a.id, x.b.id}, {x.id}, {x.id}])
        assert asked == ([] if busy == "PARTY" else [(x.id, True)]) and (held_state(api, x), times(api, x)) == before
        other.rollback()
    asked.clear()
    assert run(api, work) == (0, "7s", False, [set(), set(), set()]) and asked == [(x.id, True)]
    assert (held_state(api, x), times(api, x)) == before
