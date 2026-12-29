from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import pytest
from backoffice.pools import POOLS
from test_boarding import add, make_call, make_shift
from test_drivers import operator  # noqa: F401

numbers, days = count(770000), count(1)
MINUTE = timedelta(minutes=1)
PATHS = ("trips", "trips/trip_none/parties", "pools", "pools/pool_none")
SHARED = ("shared_started_at", "shared_ended_at", "shared_seconds")


@pytest.fixture(autouse=True)
def own_data(api, monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)
    before = {i for i, in api.sql("select application_id from applications")}
    yield
    made = [i for i, in api.sql("select application_id from applications where status = 'SUBMITTED'") if i not in before]
    api.sql("update applications set status = 'APPROVED', reviewed_at = now() where application_id = any(%s)", made)


@pytest.fixture
def get(api, operator):  # noqa: F811
    token = operator("ADMIN")["access_token"]
    return lambda path, code=200, error=None, **params: api("GET", f"/admin/{path}", token, code, error, params=params)


@pytest.fixture
def day():
    return datetime(2031, 1, 1, tzinfo=timezone.utc) + timedelta(days=next(days))


def z(at):
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def period(day):
    return {"from": z(day), "to": z(day + timedelta(days=1))}


def pool_id(proposal):
    return "pool_" + proposal.removeprefix("prop_")


def event(api, proposal, call, at, kind="PROPOSED", version=1):
    add(api, "dispatch_events", proposal_id=proposal, call_id=call.id, kind=kind, actor="SYSTEM", version=version, created_at=at)


def propose(api, calls, at, status="CONFIRMED", prior=None, **columns):
    now = datetime.now(timezone.utc)
    if prior:
        columns = {"prior_proposal_id": prior, "kind": "CHANGE", **columns}
    proposal = add(api, "proposals", **{"pickup_at": now, "expires_at": now, "status": status, "route_plan": "{}", "entrance": "동문", **columns})
    for call in calls:
        add(api, "offer_parties", proposal_id=proposal, call_id=call.id, solo_est=15000, pooled_est=9000, detour=0, wait=0)
        if at:
            event(api, proposal, call, at)
    return proposal


def ride(api, proposal, calls, at, status="ASSIGNED", rides=None, **columns):
    driver = make_shift(api)
    trip = add(api, "trips", **{"shift_id": driver.shift, "final_proposal_id": proposal, "status": status, "plate_shown": driver.plate, "assigned_at": at,
                                **columns})
    parties = []
    for i, call in enumerate(calls):
        party = add(api, "trip_parties", trip_id=trip, accepted_proposal_id=proposal, call_id=call.id, pin_ref="p", current_rep_id=call.people[0].participant)
        for j, who in enumerate(call.people):
            boarded, alighted, state = rides[i][j] if rides else (None, None, "WAITING")
            who.ride = add(api, "trip_passengers", trip_party_id=party, participant_id=who.participant, status=state,
                           boarded_at=boarded is not None and at + boarded * MINUTE or None, alighted_at=alighted is not None and at + alighted * MINUTE or None)
        parties.append(party)
    return SimpleNamespace(id=trip, driver=driver, proposal=proposal, calls=calls, parties=parties,
                           no=api.sql("select trip_no from trips where trip_id = %s", trip)[0][0])


def travel(api, at, sizes=(1, 1), **kw):
    calls = [make_call(api, n) for n in sizes]
    return ride(api, propose(api, calls, at), calls, at + MINUTE, **kw)


def ids(page, name="trip_id"):
    return [i[name] for i in page["items"]]


def test_permission(api, operator):  # noqa: F811
    denied = operator("NO_TRIP_READ")["access_token"]
    for path in PATHS:
        api("GET", f"/admin/{path}", None, 401, "UNAUTHORIZED")
        api("GET", f"/admin/{path}", denied, 403, "PERMISSION_DENIED")
    for role in ("CUSTOMER_SUPPORT", "DRIVER_REVIEWER", "ADMIN"):
        token = operator(role)["access_token"]
        api("GET", "/admin/trips", token)
        api("GET", "/admin/pools", token)
        api("GET", "/admin/trips/trip_none/parties", token, 404, "TRIP_NOT_FOUND")
        api("GET", "/admin/pools/pool_none", token, 404, "POOL_NOT_FOUND")


@pytest.mark.parametrize("path", ["trips", "pools"])
@pytest.mark.parametrize("query", [{"status": "NONE"}, {"size": 101}, {"page": 0}, {"from": "2026-12-24"}, {"keyword": "가" * 51}])
def test_bad_search(get, path, query):
    get(path, 400, "INVALID_REQUEST", **query)


def test_search_trips(api, get, day):
    x = travel(api, day, (2, 1))
    [item] = get("trips", **period(day))["items"]
    assert item == {"trip_id": x.id, "trip_no": f"T-{x.no:04d}", "status": "ASSIGNED", "driver_id": x.driver.id, "plate_number": x.driver.plate,
                    "party_count": 2, "passenger_count": 3, "assigned_at": z(day + MINUTE), "started_at": None, "ended_at": None}


def test_trip_keyword(api, get, day):
    x, other = travel(api, day), travel(api, day)
    driver_no, = api.sql("select driver_no from drivers where driver_id = %s", x.driver.id)[0]
    who = x.calls[1].people[0].id
    member_no, = api.sql("select member_no from members where member_id = %s", who)[0]
    plate = x.driver.plate
    for keyword in (f"T-{x.no:04d}", f"t-{x.no}", f"D-{driver_no:04d}", f"d-{driver_no}", plate, plate.replace(" ", ""), f" {plate[3:]} ", who):
        assert ids(get("trips", keyword=keyword, **period(day))) == [x.id], keyword
    for number in (x.no, driver_no, member_no, f"{member_no:06d}"):
        assert x.id in ids(get("trips", keyword=str(number), **period(day))), number
    assert set(ids(get("trips", keyword="", **period(day)))) == {x.id, other.id}
    for keyword in ("T-0", "없는번호", "T-", "9" * 40, "%", "김윤서", f"D-{x.no + 5000}"):
        assert ids(get("trips", keyword=keyword, **period(day))) == [], keyword


def test_moved_customer_does_not_find_the_old_trip(api, get, day):
    x = travel(api, day)
    who = x.calls[0].people[0].id
    api.sql("update trip_parties set left_at = %s where trip_party_id = %s", day + 2 * MINUTE, x.parties[0])
    assert ids(get("trips", keyword=who, **period(day))) == []


def test_trip_status_period_and_pages(api, get, day):
    made = {s: travel(api, day + i * MINUTE, status=s).id
            for i, s in enumerate(("ASSIGNED", "IN_PROGRESS", "COMPLETED", "CANCELED", "INTERRUPTED"))}
    for status, trip in made.items():
        assert ids(get("trips", status=status, **period(day))) == [trip]
    assert ids(get("trips", **period(day))) == list(reversed(made.values()))
    assert ids(get("trips", **{"from": z(day + 2 * MINUTE), "to": z(day + 4 * MINUTE)})) == [made["COMPLETED"], made["IN_PROGRESS"]]

    same = sorted(travel(api, day + 60 * MINUTE).id for _ in range(5))
    late = {"from": z(day + 60 * MINUTE), "to": z(day + 70 * MINUTE)}
    pages = [get("trips", page=n, size=2, status="ASSIGNED", keyword="서울32바", **late) for n in (1, 2, 3, 4)]
    assert [ids(p) for p in pages] == [same[:2], same[2:4], same[4:], []]
    assert all((p["total_count"], p["size"]) == (5, 2) for p in pages) and [p["page"] for p in pages] == [1, 2, 3, 4]


def test_trip_parties(api, get, day):
    x = travel(api, day, (2, 1), status="COMPLETED", rides=[[(5, 20, "ALIGHTED"), (None, None, "NO_SHOW")], [(6, 30, "ALIGHTED")]], started_at=day + 8 * MINUTE)
    policy, = api.sql("select policy_id from calls where call_id = %s", x.calls[0].id)[0]
    order = add(api, "orders", trip_party_id=x.parties[0], policy_id=policy, base_fare=9000, final_fare=9000)
    api.sql("update trip_parties set current_rep_id = %s where trip_party_id = %s", x.calls[0].people[1].participant, x.parties[0])
    api.sql("update trip_parties set current_rep_id = null where trip_party_id = %s", x.parties[1])
    a, b = x.calls[0].people
    c, = x.calls[1].people
    at = day + MINUTE
    assert get(f"trips/{x.id}/parties") == {"items": [
        {"trip_party_id": x.parties[0], "call_id": x.calls[0].id, "representative_customer_id": b.id, "order_id": order, "passengers": [
            {"participant_id": a.participant, "status": "ALIGHTED", "boarded_at": z(at + 5 * MINUTE), "alighted_at": z(at + 20 * MINUTE)},
            {"participant_id": b.participant, "status": "NO_SHOW", "boarded_at": None, "alighted_at": None}]},
        {"trip_party_id": x.parties[1], "call_id": x.calls[1].id, "representative_customer_id": None, "order_id": None, "passengers": [
            {"participant_id": c.participant, "status": "ALIGHTED", "boarded_at": z(at + 6 * MINUTE), "alighted_at": z(at + 30 * MINUTE)}]}]}


def test_trip_parties_match_party_count(api, get, day):
    x = travel(api, day, (1, 1, 1))

    def check(*parties):
        assert ids(get(f"trips/{x.id}/parties"), "trip_party_id") == list(parties)
        assert get(f"trips/{x.id}")["party_count"] == len(parties)
    check(*x.parties)
    api.sql("update trip_parties set left_at = %s where trip_party_id = %s", day + 2 * MINUTE, x.parties[0])
    check(*x.parties[1:])
    api.sql("update trips set status = 'INTERRUPTED', started_at = %s where trip_id = %s", day + 5 * MINUTE, x.id)
    api.sql("update trip_parties set left_at = %s where trip_party_id = %s", day + 9 * MINUTE, x.parties[1])
    check(*x.parties[1:])
    api.sql("update trips set status = 'CANCELED', started_at = null where trip_id = %s", x.id)
    check(*x.parties)


def test_details_are_audited(api, get, day):
    x = travel(api, day)
    get(f"trips/{x.id}/parties")
    get(f"pools/{pool_id(x.proposal)}")
    get("trips/trip_none/parties", 404, "TRIP_NOT_FOUND")
    get("pools/pool_none", 404, "POOL_NOT_FOUND")
    for kind, target, action in (("TRIP", x.id, "TRIP_PARTIES_READ"), ("POOL", pool_id(x.proposal), "TRIP_READ")):
        [log] = get("audit-logs", target_type=kind, target_id=target)["items"]
        assert (log["action"], log["result"]) == (action, "SUCCEEDED")
    for target in ("trip_none", "pool_none"):
        assert get("audit-logs", target_id=target)["items"] == []


def test_slow_pool_reads_are_stopped(api, get, day, monkeypatch):
    x = travel(api, day)
    monkeypatch.setattr("backoffice.pools.TIME_LIMIT", "100ms")
    monkeypatch.setattr("backoffice.pools.POOLS", f"{POOLS} cross join (select pg_sleep(1)) slow")
    for path in ("pools", f"pools/{pool_id(x.proposal)}"):
        get(path, 500, "INTERNAL_SERVER_ERROR")
    monkeypatch.undo()
    get(f"pools/{pool_id(x.proposal)}")


def test_pool_list_and_detail(api, get, day):
    x = travel(api, day)
    calls = sorted(c.id for c in x.calls)
    summary = {"pool_id": pool_id(x.proposal), "trip_id": x.id, "driver_id": x.driver.id, "status": "MATCHED", "call_ids": calls,
               "proposed_at": z(day), "matched_at": z(day + MINUTE)}
    assert get("pools", **period(day)) == {"items": [summary], "page": 1, "size": 20, "total_count": 1}
    policy, = api.sql("select policy_id from calls where call_id = %s", calls[0])[0]
    assert get(f"pools/{pool_id(x.proposal)}") == {
        **summary, "consents": [{"call_id": i, "decision": None, "replied_at": None} for i in calls],
        **dict.fromkeys(SHARED), "policy_id": policy}


def test_one_party_is_not_a_pool(api, get, day):
    x = travel(api, day, (3,))
    assert get("pools", **period(day))["total_count"] == 0
    get(f"pools/{pool_id(x.proposal)}", 404, "POOL_NOT_FOUND")


@pytest.mark.parametrize("trip, proposal, status", [
    (None, "HELD", "PROPOSED"), (None, "REP_PENDING", "PROPOSED"), (None, "DRIVER_PENDING", "PROPOSED"), (None, "CONFIRMED", "MATCHED"), (None, "CLOSED", "CLOSED"),
    ("ASSIGNED", "CONFIRMED", "MATCHED"), ("IN_PROGRESS", "CONFIRMED", "MATCHED"), ("COMPLETED", "CONFIRMED", "COMPLETED"),
    ("CANCELED", "CONFIRMED", "CLOSED"), ("INTERRUPTED", "CONFIRMED", "CLOSED"), ("ASSIGNED", "CLOSED", "MATCHED")])
def test_pool_status(api, get, day, trip, proposal, status):
    calls = [make_call(api, 1), make_call(api, 1)]
    made = propose(api, calls, day, proposal)
    x = trip and ride(api, made, calls, day + MINUTE, trip)
    for search in ("PROPOSED", "MATCHED", "COMPLETED", "CLOSED"):
        assert ids(get("pools", status=search, **period(day)), "pool_id") == ([pool_id(made)] if search == status else [])
    seen = get(f"pools/{pool_id(made)}")
    assert (seen["status"], seen["trip_id"], seen["matched_at"]) == (status, x and x.id, x and z(day + MINUTE))
    assert seen["driver_id"] == (x and x.driver.id)


def test_proposed_driver_is_shown_before_the_trip(api, get, day):
    driver = make_shift(api)
    made = propose(api, [make_call(api, 1), make_call(api, 1)], day, shift_id=driver.shift)
    assert get(f"pools/{pool_id(made)}")["driver_id"] == driver.id


def test_changed_pickup_is_the_same_pool(api, get, day):
    calls = [make_call(api, 1), make_call(api, 1)]
    first = propose(api, calls, day)
    second = propose(api, calls, day + 5 * MINUTE, prior=first)
    third = propose(api, calls, day + 9 * MINUTE, "REP_PENDING", prior=second)
    [item] = get("pools", **period(day))["items"]
    assert (item["pool_id"], item["proposed_at"], item["status"]) == (pool_id(first), z(day), "PROPOSED")
    x = ride(api, second, calls, day + 6 * MINUTE)
    [item] = get("pools", **period(day))["items"]
    assert (item["pool_id"], item["trip_id"], item["status"]) == (pool_id(first), x.id, "MATCHED")
    for later in (second, third):
        get(f"pools/{pool_id(later)}", 404, "POOL_NOT_FOUND")


def test_new_proposal_after_another_is_its_own_pool(api, get, day):
    calls = [make_call(api, 1), make_call(api, 1)]
    first = propose(api, calls, day, "CLOSED")
    second = propose(api, calls, day + MINUTE, "REP_PENDING", prior=first, kind="INITIAL")
    assert [(i["pool_id"], i["status"]) for i in get("pools", **period(day))["items"]] == [(pool_id(second), "PROPOSED"), (pool_id(first), "CLOSED")]


def test_refused_change_keeps_the_original(api, get, day):
    a, b, c = (make_call(api, 1) for _ in range(3))
    first = propose(api, [a, b], day)
    x = ride(api, first, [a, b], day + MINUTE)
    propose(api, [a, b, c], day + 5 * MINUTE, "CLOSED", prior=first, target_trip_id=x.id)
    for call in (a, b):
        event(api, first, call, day, "REP_ACCEPTED")
    api.sql("update offer_parties set decision = 'ACCEPTED', replied_at = %s where proposal_id = %s", day, first)
    [item] = get("pools", **period(day))["items"]
    assert (item["pool_id"], item["status"], item["trip_id"], item["call_ids"]) == (pool_id(first), "MATCHED", x.id, sorted([a.id, b.id]))
    seen = get(f"pools/{pool_id(first)}")
    assert [(i["decision"], i["replied_at"]) for i in seen["consents"]] == [("ACCEPTED", z(day))] * 2


def test_latest_proposal_without_a_trip(api, get, day):
    calls = [make_call(api, 1) for _ in range(4)]
    first = propose(api, calls[:2], day)
    older = propose(api, calls[:3], day + 9 * MINUTE, "REP_PENDING", prior=first, pickup_at=day + 900 * MINUTE, expires_at=day + 900 * MINUTE)
    propose(api, calls, day + 5 * MINUTE, "CLOSED", prior=first, pickup_at=day, expires_at=day)
    event(api, older, calls[0], day + 20 * MINUTE, "HELD")
    seen = get(f"pools/{pool_id(first)}")
    assert (seen["status"], len(seen["call_ids"])) == ("CLOSED", 4)
    below = propose(api, calls[:2], day + 30 * MINUTE, "HELD", prior=older)
    assert len(get(f"pools/{pool_id(first)}")["call_ids"]) == 4 and below


def test_pool_order_and_period(api, get, day):
    pair = [make_call(api, 1), make_call(api, 1)]
    made = [pool_id(propose(api, pair, day + n * MINUTE)) for n in (3, 1, 2)]
    same = sorted(pool_id(propose(api, pair, day + 60 * MINUTE)) for _ in range(5))
    unknown = [pool_id(propose(api, pair, None)) for _ in range(2)]
    assert ids(get("pools", **period(day)), "pool_id") == [*same, made[0], made[2], made[1]]
    assert ids(get("pools", **{"from": z(day + 2 * MINUTE), "to": z(day + 3 * MINUTE)}), "pool_id") == [made[2]]
    late = {"from": z(day + 60 * MINUTE)}
    pages = [get("pools", page=n, size=2, status="MATCHED", keyword=pair[0].id, **late) for n in (1, 2, 3, 4)]
    assert [ids(p, "pool_id") for p in pages] == [same[:2], same[2:4], same[4:], []] and {p["total_count"] for p in pages} == {5}

    mine = get("pools", keyword=pair[0].id)["items"]
    assert [i["pool_id"] for i in mine[-2:]] == sorted(unknown) and [i["proposed_at"] for i in mine[-2:]] == [None, None]
    for query in ({"from": z(day)}, {"to": z(day + timedelta(days=1))}):
        assert not set(unknown) & set(ids(get("pools", keyword=pair[0].id, **query), "pool_id"))
    assert get(f"pools/{unknown[0]}")["proposed_at"] is None


def test_pool_keyword(api, get, day):
    x, other = travel(api, day), travel(api, day)
    mine = pool_id(x.proposal)
    call_no, policy = api.sql("select call_no, policy_id from calls where call_id = %s", x.calls[1].id)[0]
    for keyword in (mine, f" {mine} ", x.calls[1].id, x.id, f"T-{x.no:04d}", f"t-{x.no}", policy):
        assert ids(get("pools", keyword=keyword, **period(day)), "pool_id") == [mine], keyword
    for number in (call_no, x.no):
        assert mine in ids(get("pools", keyword=str(number), **period(day)), "pool_id"), number
    assert get("pools", keyword="", **period(day))["total_count"] == 2
    for keyword in ("T-0", "pool_", "없는번호", "9" * 40, x.proposal, "%"):
        assert ids(get("pools", keyword=keyword, **period(day)), "pool_id") == [], keyword
    assert other


def test_only_the_current_answer_is_a_consent(api, get, day):
    calls = sorted((make_call(api, 1) for _ in range(3)), key=lambda c: c.id)
    made = propose(api, calls, day, "REP_PENDING", version=2)
    for call, decision, version in zip(calls, ("ACCEPTED", "DECLINED", "ACCEPTED"), (2, 2, 1)):
        api.sql("update offer_parties set decision = %s, replied_at = %s where proposal_id = %s and call_id = %s", decision, day + MINUTE, made, call.id)
        event(api, made, call, day + MINUTE, f"REP_{decision}", version)
    assert get(f"pools/{pool_id(made)}")["consents"] == [
        {"call_id": calls[0].id, "decision": "ACCEPTED", "replied_at": z(day + MINUTE)},
        {"call_id": calls[1].id, "decision": "DECLINED", "replied_at": z(day + MINUTE)},
        {"call_id": calls[2].id, "decision": None, "replied_at": None}]


def test_policy_of_the_first_call(api, get, day):
    x = travel(api, day)
    first = min(c.id for c in x.calls)
    policies = dict(api.sql("select call_id, policy_id from calls where call_id = any(%s)", [c.id for c in x.calls]))
    assert len(set(policies.values())) == 2 and get(f"pools/{pool_id(x.proposal)}")["policy_id"] == policies[first]


OFF = "ALIGHTED"


@pytest.mark.parametrize("rides, shared", [
    ([[(0, 30, OFF)], [(2, 20, OFF)]], (2, 20, 18)),
    ([[(0, 10, OFF)], [(1, 20, OFF)], [(2, 30, OFF)]], (1, 20, 19)),
    ([[(0, 5, OFF), (0, 30, OFF)], [(2, 20, OFF)]], (2, 20, 18)),
    ([[(0, 10, OFF)], [(5, 40, OFF)], [(20, 30, OFF)]], (5, 30, 15)),
    ([[(0, 30, OFF), (None, None, "NO_SHOW")], [(2, 20, OFF)]], (2, 20, 18)),
    ([[(0, 30, OFF)], [(None, None, "NO_SHOW")]], None),
    ([[(0, 30, OFF), (1, 25, OFF)], [(None, None, "NO_SHOW")]], None),
    ([[(0, 10, OFF)], [(10, 20, OFF)]], None),
    ([[(0, 30, OFF)], [(2, None, "BOARDED")]], None),
    ([[(0, 30, OFF)], [(2, 20, OFF)], [(None, 20, OFF)]], None),
    ([[(0, 30, OFF)], [(2, 20, OFF), (None, None, "WAITING")]], None)])
def test_shared_time(api, get, day, rides, shared):
    x = travel(api, day, tuple(len(r) for r in rides), status="COMPLETED", rides=rides, started_at=day + 3 * MINUTE)
    seen, at = get(f"pools/{pool_id(x.proposal)}"), day + MINUTE
    want = (z(at + shared[0] * MINUTE), z(at + shared[1] * MINUTE), shared[2] * 60) if shared else (None, None, None)
    assert tuple(seen[k] for k in SHARED) == want


def test_party_that_left_before_the_start_does_not_block_shared_time(api, get, day):
    x = travel(api, day, (1, 1, 1), status="COMPLETED", rides=[[(0, 30, OFF)], [(2, 20, OFF)], [(None, None, "WAITING")]], started_at=day + 5 * MINUTE)
    api.sql("update trip_parties set left_at = %s where trip_party_id = %s", day + 2 * MINUTE, x.parties[2])
    assert get(f"pools/{pool_id(x.proposal)}")["shared_seconds"] == 18 * 60


def test_no_personal_information(api, get, day):
    x = travel(api, day)
    phone, = api.sql("select phone from members where member_id = %s", x.calls[0].people[0].id)[0]
    seen = str([get(p) for p in ("trips", f"trips/{x.id}/parties", "pools", f"pools/{pool_id(x.proposal)}")])
    assert "김윤서" not in seen and "김도현" not in seen and phone not in seen


@pytest.mark.parametrize("path, module", [("trips", "service"), ("pools", "pools")])
def test_total_count_matches_items(api, get, day, monkeypatch, path, module):
    import backoffice.pools
    import backoffice.service
    x = travel(api, day)
    target = getattr(backoffice, module)
    real = target.read_page

    class Conn:
        def __init__(self, conn):
            self.conn = conn

        async def execute(self, query, values=None):
            result = await self.conn.execute(query, values)
            if query.startswith("select count"):
                api.sql("update trips set status = 'COMPLETED' where trip_id = %s", x.id)
            return result
    monkeypatch.setattr(target, "read_page", lambda conn, *args: real(Conn(conn), *args))
    status = "ASSIGNED" if path == "trips" else "MATCHED"
    seen = get(path, status=status, **period(day))
    assert (seen["total_count"], len(seen["items"])) == (1, 1) and seen["items"][0]["status"] == status
    assert api.sql("select status from trips where trip_id = %s", x.id) == [("COMPLETED",)]


def test_pool_is_found_by_calls_of_earlier_and_refused_proposals(api, get, day):
    a, b, c, d = (make_call(api, 1) for _ in range(4))
    first = propose(api, [a, b], day)
    second = propose(api, [a, c], day + MINUTE, prior=first)
    x = ride(api, second, [a, c], day + 2 * MINUTE)
    propose(api, [a, c, d], day + 5 * MINUTE, "CLOSED", prior=second, target_trip_id=x.id)
    other = travel(api, day)
    for call in (a, b, c, d):
        call_no, policy = api.sql("select call_no, policy_id from calls where call_id = %s", call.id)[0]
        for keyword in (call.id, policy):
            [item] = get("pools", keyword=keyword, **period(day))["items"]
            assert (item["pool_id"], item["call_ids"]) == (pool_id(first), sorted([a.id, c.id])), keyword
        found = ids(get("pools", keyword=str(call_no), **period(day)), "pool_id")
        assert pool_id(first) in found and found.count(pool_id(first)) == 1
    assert ids(get("pools", keyword=other.calls[0].id, **period(day)), "pool_id") == [pool_id(other.proposal)]
