"""실제 Postgres와 HTTP로 확인한다. 아직 없는 모듈(길찾기 결과, 요금, B의 칸 점유와 기사 요청)만 여기서 대신한다."""
import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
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


class FakeDispatch:
    """B(배차)를 대신한다. 점유는 reservations에, 기사 요청 회차는 시험용 표에 저장한다."""
    seconds = 600  # 점유나 정차가 끝날 때까지
    is_broken = False  # 점유를 풀다가 오류
    before_commit = None  # 기사 요청을 저장한 직후에 할 일
    while_locked = None  # 점유를 잡거나 확인한 직후, 매칭이 호출과 구성원을 잠근 동안에 할 일

    async def hold(self, conn, proposal_id, candidate, pickup_at):
        from matching.proposals import Hold
        cur = await conn.execute("insert into bays (zone_id, bay_no, status) values (%s, %s, 'OPEN') returning bay_id, clock_timestamp()",
                                 (candidate.pickup_point_id, str(next(bays))))
        bay, held_at = await cur.fetchone()
        hold = Hold(held_at, held_at + timedelta(seconds=self.seconds))
        await conn.execute("insert into reservations (bay_id, proposal_id, start_at, end_at, seat_count, status, expires_at) values (%s, %s, %s, %s, %s, 'HELD', %s)",
                           (bay, proposal_id, pickup_at, pickup_at + minutes(5), candidate.headcount, hold.deadline_at))
        if self.while_locked:
            await self.while_locked()
        return hold

    async def is_held(self, conn, proposal_id):
        cur = await conn.execute("select 1 from reservations where proposal_id = %s and status = 'HELD' and expires_at > clock_timestamp() for update", (proposal_id,))
        if self.while_locked:
            await self.while_locked()
        return await cur.fetchone() is not None

    async def release(self, conn, proposal_id, reason):
        await conn.execute("delete from reservations where proposal_id = %s", (proposal_id,))
        if self.is_broken:
            raise RuntimeError("release")

    async def request_driver(self, conn, proposal_id, version):
        await conn.execute("insert into test_driver_rounds (proposal_id, version, round) values (%s, %s, 1)", (proposal_id, version))
        if self.before_commit:
            await self.before_commit()


@pytest.fixture(autouse=True)
def dispatch(api):
    from matching import proposals
    api.sql("drop table if exists test_driver_rounds")
    api.sql("create table test_driver_rounds (proposal_id text, version int, round int, primary key (proposal_id, round))")
    fake = FakeDispatch()
    proposals.connect_dispatch(fake)
    yield fake
    proposals.connect_dispatch(None)
    api.sql("drop table test_driver_rounds")


def minutes(value):
    return timedelta(minutes=value)


@pytest.fixture
def spot(api):
    """테스트마다 5km 넘게 떨어진 승차 구역을 써서 다른 테스트의 구역과 섞이지 않게 한다."""
    lat = 33 + next(spots) * 0.05
    venue = add(api, "event_venues", name="시험장")
    zone = add(api, "zones", event_venue_id=venue, name="A구역", location=f"SRID=4326;POINT(127 {lat})", status="OPEN", sign_text="안내판")
    return SimpleNamespace(lat=lat, zone=zone)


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


def save(api, found, later=120, **changes):
    """승차는 later초 뒤다. changes는 둘째 일행의 견적에만 넣는다."""
    from matching import proposals

    async def work(conn):
        good = {"solo_est": 15000, "pooled_est": 9000, "cap": 10000, "route_plan_id": found.route_plan_id,
                "route_plan_version": found.route_plan_version, "expires_at": datetime.now(timezone.utc) + minutes(5)}
        first, second = found.parties
        quotes = {first.call_id: proposals.Quote(**good), second.call_id: proposals.Quote(**{**good, **changes})}
        return await proposals.create(conn, found, quotes, "동문", found.window.start_at + timedelta(seconds=later))
    return run(api, work)


@pytest.fixture
def pair(api, spot, dispatch):
    def go(size=1, hold=600, **kw):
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


def kinds(api, x):
    return [kind for kind, in api.sql("select kind from dispatch_events where proposal_id = %s order by created_at, dispatch_event_id", x.id)]


def state(api, x):
    return api.sql("select status, close_reason from proposals where proposal_id = %s", x.id)[0]


def details(api, x):
    """제안을 닫을 때 남긴 상세 사유. 닫지 않았으면 비어 있다."""
    return [reason for reason, in api.sql("select reason from dispatch_events where proposal_id = %s and kind = 'HOLD_RELEASE_REQUESTED'", x.id)]


def holds(api, x):
    return api.sql("select count(*) from reservations where proposal_id = %s", x.id)[0][0]


def close(api, x):
    from matching import proposals
    return run(api, lambda conn: proposals.close_expired(conn, proposal_id=x.id))


def consume(api, x):
    """다른 테스트가 남긴 일은 건드리지 않고 이 제안의 일만 처리한다."""
    from matching import proposals
    return run(api, lambda conn: proposals.consume_next(conn, proposal_id=x.id))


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
    assert [(p.pickup_point_id, p.walk_seconds) for p in first.pickups] == [(spot.zone, 0)]
    assert len(first.dropoffs) == 2 and set(first.dropoffs) | {spot.zone} <= points.keys()
    assert (second.gender_rule, second.pool_consent) == ("ANY", False)
    api.sql("update zones set status = 'CLOSED' where zone_id = %s", spot.zone)
    assert run(api, lambda conn: repository.load_requests(conn, [a.id]))[0][0].pickups == ()


def test_both_accept_and_hand_over_once(api, pair):
    x = pair(size=2)
    seen = api("GET", f"/customer/dispatch-proposals/{x.id}", x.a.rep.token)
    assert (seen["status"], seen["version"], seen["call_id"], seen["companion_count"]) == ("REP_PENDING", 1, x.a.id, 1)
    assert (seen["is_representative"], seen["is_response_required"], seen["decision"]) == (True, True, None)
    assert (seen["solo_fare_est"], seen["pooled_fare_est"], seen["fare_cap"]) == (15000, 9000, 10000)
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
    assert [e[2] for e in sent] == [2, 3, 4]
    # 새 키로 같은 결정을 다시 보내면 기존 결과를, 다른 결정이면 오류를 준다
    assert reply(api, x, x.b.rep) == second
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


def test_declined_pair_is_not_proposed_again(api, pair):
    x = pair()
    reply(api, x, x.a.rep)
    data = reply(api, x, x.b.rep, "DECLINED")
    assert (data["status"], data["close_reason"], data["is_all_accepted"]) == ("CLOSED", "REP_REJECTED", False)
    assert kinds(api, x)[-2:] == ["REP_DECLINED", "HOLD_RELEASE_REQUESTED"]
    seen = api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)
    assert (seen["matching_status"], seen["proposal"]["close_reason"]) == ("SEARCHING", "REP_REJECTED")
    assert reply(api, x, x.b.rep, "DECLINED") == data
    again = reply(api, x, x.a.rep)
    assert (again["decision"], again["status"], again["close_reason"]) == ("ACCEPTED", "CLOSED", "REP_REJECTED")
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_ALREADY_RESPONDED")
    assert holds(api, x) == 0 and details(api, x) == ["REP_REJECTED"]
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
    dispatch.seconds = 600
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
    dispatch.seconds = 600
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


def test_one_offer_is_never_handed_over(api, pair):
    x = pair()
    api.sql("delete from offer_parties where proposal_id = %s and call_id = %s", x.id, x.b.id)
    reply(api, x, x.a.rep, status=409, error="PROPOSAL_CLOSED")
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x)
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["OFFER_INVALID"]


def test_canceled_call_blocks_the_hand_over(api, pair):
    x = pair()
    reply(api, x, x.a.rep)
    api.sql("update calls set status = 'CANCELED' where call_id = %s", x.a.id)
    reply(api, x, x.b.rep, status=409, error="PROPOSAL_CLOSED")
    assert "DRIVER_SEARCH_REQUESTED" not in kinds(api, x)
    assert state(api, x) == ("CLOSED", "CALL_CANCELED") and details(api, x) == ["CALL_CANCELED"]
    assert api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)["dispatch_status"] == "ENDED"


def unfinished(api, x):
    return api.sql("select count(*) from dispatch_events where proposal_id = %s and kind = 'DRIVER_SEARCH_REQUESTED' and notified_at is null", x.id)[0][0]


def test_hand_over_survives_a_crash(api, pair, dispatch):
    from matching import proposals
    x = pair()
    reply(api, x, x.a.rep)
    assert consume(api, x) is None and rounds(api, x) == []
    reply(api, x, x.b.rep)

    async def crash():
        async with await connect(api) as other:  # 처리하는 동안 다른 소비자는 기다리지 않고 지나간다
            assert await proposals.consume_next(other, proposal_id=x.id) is None
        raise RuntimeError
    dispatch.before_commit = crash
    with pytest.raises(RuntimeError):
        consume(api, x)
    assert rounds(api, x) == [] and unfinished(api, x) == 1

    dispatch.before_commit = None
    assert consume(api, x) == x.id and rounds(api, x) == [(1, 1)] and unfinished(api, x) == 0
    assert consume(api, x) is None and rounds(api, x) == [(1, 1)]


@pytest.mark.parametrize("change, expected, detail", [
    ("update calls set status = 'CANCELED' where call_id = (select min(call_id) from offer_parties where proposal_id = %s)",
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
    from matching import proposals
    x, consumed = agreed, []
    expire(api, x)
    dispatch.is_broken = True
    with pytest.raises(RuntimeError):
        close(api, x)
    assert state(api, x) == ("DRIVER_PENDING", None) and holds(api, x) == unfinished(api, x) == 1  # 모두 되돌아간다
    dispatch.is_broken = False

    async def consume_meanwhile():
        async with await connect(api) as other:
            consumed.append(await proposals.consume_next(other, proposal_id=x.id))
    dispatch.while_locked = consume_meanwhile
    assert close(api, x) == 1 and consumed == [None]
    dispatch.while_locked = None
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
        waited = expire_during(api, patch, x, "lock_handoff")
        with pytest.raises(RuntimeError):
            consume(api, x)
    assert waited == [True]
    assert state(api, x) == ("DRIVER_PENDING", None) and holds(api, x) == unfinished(api, x) == 1  # 모두 되돌아간다
    assert details(api, x) == rounds(api, x) == []

    dispatch.is_broken = False
    with monkeypatch.context() as patch:
        waited = expire_during(api, patch, x, "lock_handoff")
        assert consume(api, x) is None
    assert waited == [True]
    assert state(api, x) == ("CLOSED", "RECHECK_FAILED") and details(api, x) == ["DEADLINE_PASSED"]
    assert holds(api, x) == unfinished(api, x) == 0 and rounds(api, x) == []


def test_old_hand_over_is_ignored_when_the_deadline_passes_after_locking(api, agreed, monkeypatch):
    x = agreed
    api.sql("update proposals set version = 2 where proposal_id = %s", x.id)
    waited = expire_during(api, monkeypatch, x, "lock_handoff")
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
    assert (before["matching_status"], before["state_version"], before["is_representative"], before["proposal"]) == ("SEARCHING", 1, False, None)
    assert 600 <= before["elapsed_seconds"] < 630 and 1170 < before["remaining_seconds"] <= 1200
    changed = edit(api, call, 1, wait_limit_minutes=20, detour_limit_minutes=5, headers=headers)
    assert changed["preferences"] == {"taxi_type": "MEDIUM", "gender_rule": "SAME_GENDER", "max_size": 3, "walk_limit_minutes": 5,
                                      "wait_limit_minutes": 20, "detour_limit_minutes": 5}
    assert (changed["requested_at"], changed["state_version"]) == (before["requested_at"], 2)
    assert edit(api, call, 1, wait_limit_minutes=20, detour_limit_minutes=5, headers=headers) == changed
    after = api("GET", path, call.rep.token)
    assert after["preferences"] == changed["preferences"] and 570 < after["remaining_seconds"] <= 600
    assert api.sql("select wait_limit_at - requested_at from calls where call_id = %s", call.id) == [(minutes(20),)]
    edit(api, call, 2, 409, "WAIT_LIMIT_ELAPSED", wait_limit_minutes=10)
    edit(api, call, 1, 409, "VERSION_CONFLICT", walk_limit_minutes=3)
    edit(api, call, 2, 409, "MIXED_CONSENT_REQUIRED", gender_rule="ANY")
    edit(api, call, 2, 400, "INVALID_REQUEST", max_size=2)
    edit(api, call, 2, 400, "INVALID_REQUEST")
    edit(api, call, 2, 400, "INVALID_REQUEST", walk_limit_minutes=None)
    edit(api, call, 2, 403, "NOT_REPRESENTATIVE", who=call.people[1], walk_limit_minutes=3)
    edit(api, call, 2, 403, "NOT_CALL_MEMBER", who=person(api, "customer"), walk_limit_minutes=3)
    assert api("GET", path, call.rep.token)["state_version"] == 2
    assert [(e[0], e[2]) for e in events(api, call.id)] == [("matching.updated", 2)]


def test_preferences_wait_for_the_proposal(api, pair):
    x = pair()
    edit(api, x.a, 2, 409, "PROPOSAL_IN_PROGRESS", walk_limit_minutes=3)
    reply(api, x, x.a.rep, "DECLINED")
    assert edit(api, x.a, 3, walk_limit_minutes=3)["state_version"] == 4
    api.sql("update calls set status = 'CANCELED' where call_id = %s", x.a.id)
    edit(api, x.a, 4, 409, "CALL_NOT_SEARCHING", walk_limit_minutes=4)


def test_wait_expired_and_not_a_pool_call(api, spot):
    late, solo = pool_call(api, spot, waited=40), pool_call(api, spot)
    seen = api("GET", f"/customer/calls/{late.id}/matching", late.rep.token)
    assert (seen["matching_status"], seen["remaining_seconds"]) == ("WAIT_EXPIRED", 0)
    assert api("GET", f"/customer/calls/{late.id}/dispatch", late.rep.token)["dispatch_status"] == "ENDED"
    edit(api, late, 1, 409, "WAIT_LIMIT_ELAPSED", wait_limit_minutes=60)  # 한도를 늘려도 되살아나지 않는다
    edit(api, late, 1, 409, "WAIT_LIMIT_ELAPSED", walk_limit_minutes=3)
    api.sql("update calls set mode = 'SOLO' where call_id = %s", solo.id)
    api("GET", f"/customer/calls/{solo.id}/matching", solo.rep.token, 409, "NOT_POOL_CALL")
    assert api("GET", f"/customer/calls/{solo.id}/dispatch", solo.rep.token)["dispatch_status"] == "SEARCHING"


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
    api.sql("update calls set status = 'CONFIRMED' where call_id = any(%s)", [x.a.id, x.b.id])
    trip = add(api, "trips", shift_id=driver.shift, final_proposal_id=x.id, plate_shown=driver.plate)
    add(api, "trip_parties", trip_id=trip, accepted_proposal_id=x.id, call_id=x.a.id, pin_ref=uuid.uuid4().hex)
    seen = api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)
    assert (seen["dispatch_status"], seen["trip"]["trip_id"], seen["trip"]["driver"]) == ("ASSIGNED", trip, {"name": "김도현"})
    assert seen["trip"]["vehicle"] == {"plate_number": driver.plate, "model": "쏘나타", "color": "파란색", "taxi_type": "MEDIUM"}
    assert api("GET", f"/customer/calls/{x.a.id}/matching", x.a.rep.token)["matching_status"] == "MATCHED"
    api.sql("update trips set status = 'COMPLETED' where trip_id = %s", trip)
    api.sql("update calls set status = 'COMPLETED' where call_id = %s", x.a.id)
    assert api("GET", f"/customer/calls/{x.a.id}/dispatch", x.a.rep.token)["dispatch_status"] == "ENDED"
