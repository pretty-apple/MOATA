import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import count

import psycopg
import pytest
from test_boarding import add, events, make_call
from test_trips import absent, arrive, assert_versions_match_events, board, make_trip, start

numbers = count(760000)
PATHS = [("GET", "boarding"), ("GET", "boarding-info"), ("GET", "check-ins"), ("POST", "check-ins")]


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


@pytest.fixture
def x(api):
    x = make_trip(api, [2, 3], [4])
    x.a, x.b, x.c = x.people
    for who, name in ((x.a, "김윤서"), (x.b, "박서준"), (x.c, "지민호")):
        who.name = name
        api.sql("update members set name = %s where member_id = %s", name, who.id)
    x.ours, x.theirs = x.calls
    yield x
    api.sql("update applications set status = 'APPROVED', reviewed_at = now() where driver_id = %s", x.driver.id)


def utc(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read(api, call, who, path, status=200, error=None):
    return api("GET", f"/customer/calls/{call.id}/{path}", who.token, status, error)


def check_in(api, x, call, who, status=200, error=None, **kw):
    return api("POST", f"/customer/calls/{call.id}/check-ins", who.token, status, error, json={"proposal_id": x.proposal, **kw})


def press_together(api, x, call, *people):
    def go(who):
        return api.client.post(f"/api/v1/customer/calls/{call.id}/check-ins", headers={"Authorization": f"Bearer {who.token}"},
                               json={"proposal_id": x.proposal}).status_code
    with ThreadPoolExecutor(len(people)) as pool:
        return list(pool.map(go, people))


def saved(api, x):
    ids = [c.id for c in x.calls]
    return (api.sql("select call_id, proposal_id, checked_at from check_ins where call_id = any(%s) order by checkin_id", ids),
            api.sql("select m.ride_id, proposal_id, arrived_at from check_in_members m join check_ins using (checkin_id)"
                    " where call_id = any(%s) order by m.ride_id, proposal_id", ids),
            api.sql("select ride_id, status from trip_passengers join trip_parties using (trip_party_id) where trip_id = %s order by ride_id", x.id),
            api.sql("select state_version from calls where call_id = any(%s) order by call_id", ids),
            api.sql("select state_version from shifts where shift_id = %s", x.driver.shift),
            len(notices(api, x)))


def notices(api, x):
    return [(e[1], e[3]) for e in events(api, *[c.id for c in x.calls], x.driver.shift) if e[0] == "passenger.checked_in"]


def status_of(api, who):
    return api.sql("select status from trip_passengers where ride_id = %s", who.ride)[0][0]


def change_pickup(api, x):
    now = datetime.now(timezone.utc)
    x.proposal = add(api, "proposals", shift_id=x.driver.shift, prior_proposal_id=x.proposal, target_trip_id=x.id, kind="CHANGE", pickup_at=now,
                     expires_at=now, status="CONFIRMED", route_plan="{}", entrance="서문")
    for call in x.calls:
        add(api, "offer_parties", proposal_id=x.proposal, call_id=call.id, solo_est=15000, pooled_est=9000, detour=0, wait=0)
    api.sql("update trips set final_proposal_id = %s where trip_id = %s", x.proposal, x.id)


@pytest.mark.parametrize("method, path", PATHS)
def test_access(api, x, method, path):
    kw = {"json": {"proposal_id": x.proposal}} if method == "POST" else {}
    url = f"/customer/calls/{x.ours.id}/{path}"
    api(method, url, None, 401, "UNAUTHORIZED", **kw)
    api(method, url, x.driver.token, 401, "UNAUTHORIZED", **kw)
    api(method, url, x.c.token, 403, "NOT_CALL_MEMBER", **kw)
    api(method, f"/customer/calls/call_none/{path}", x.a.token, 404, "CALL_NOT_FOUND", **kw)
    api.sql("update party_members set invite_status = 'CANCELED' where participant_id = %s", x.b.participant)
    api(method, url, x.b.token, 403, "NOT_CALL_MEMBER", **kw)
    waiting = make_call(api)
    api(method, f"/customer/calls/{waiting.id}/{path}", waiting.people[0].token, 409, "ASSIGNMENT_NOT_READY", **kw)
    api.sql("update trip_parties set left_at = now() where call_id = %s", x.ours.id)
    api(method, url, x.a.token, 409, "ASSIGNMENT_NOT_READY", **kw)
    assert saved(api, x)[:2] == ([], [])


def test_boarding_shows_everyone_in_the_car(api, x):
    api.sql("update trip_passengers set seat_no = 'REAR_RIGHT' where ride_id = %s", x.a.ride)
    api.sql("update trips set boarding_deadline_at = now() + interval '3 minutes' where trip_id = %s", x.id)
    data = read(api, x.ours, x.b, "boarding")
    nobody = {"seat": None, "status": "WAITING", "arrived_at": None, "boarded_at": None}
    assert data == {"call_id": x.ours.id, "trip_id": x.id, "call_status": "CONFIRMED", "state_version": 0, "is_pin_checked": False,
                    "boarding_deadline_at": None, "boarded_count": 0, "total_count": 3,
                    "passengers": [{"participant_id": x.a.participant, "display_name": "김윤서", "is_my_party": True, **nobody, "seat": "REAR_RIGHT"},
                                   {"participant_id": x.b.participant, "display_name": "박서준", "is_my_party": True, **nobody},
                                   {"participant_id": x.c.participant, "display_name": "지*", "is_my_party": False, **nobody}]}
    other = read(api, x.theirs, x.c, "boarding")
    assert [p["display_name"] for p in other["passengers"]] == ["지민호", "김*", "박*"]

    check_in(api, x, x.theirs, x.c)
    arrive(api, x)
    board(api, x, x.ours, [x.a])
    data = read(api, x.ours, x.b, "boarding")
    deadline, = api.sql("select boarding_deadline_at from trips where trip_id = %s", x.id)[0]
    boarded, = api.sql("select boarded_at from trip_passengers where ride_id = %s", x.a.ride)[0]
    arrived, = api.sql("select arrived_at from check_in_members where ride_id = %s", x.c.ride)[0]
    assert (data["is_pin_checked"], data["boarding_deadline_at"], data["boarded_count"], data["total_count"]) == (True, utc(deadline), 1, 3)
    assert [(p["status"], p["arrived_at"], p["boarded_at"]) for p in data["passengers"]] == [
        ("BOARDED", None, utc(boarded)), ("WAITING", None, None), ("WAITING", utc(arrived), None)]
    assert read(api, x.theirs, x.c, "boarding")["is_pin_checked"] is False


@pytest.mark.parametrize("status, shown", [("CHECKED_IN", "WAITING"), ("PIN_VERIFIED", "WAITING"), ("RECHECK", "WAITING"), ("BOARDED", "BOARDED"),
                                           ("ALIGHTED", "ALIGHTED"), ("NO_SHOW", "NO_SHOW")])
def test_boarding_status(api, x, status, shown):
    api.sql("update trip_passengers set status = %s where ride_id = %s", status, x.c.ride)
    data = read(api, x.ours, x.a, "boarding")
    assert data["passengers"][2]["status"] == shown and data["boarded_count"] == (shown in ("BOARDED", "ALIGHTED"))


def test_a_party_that_left_is_hidden(api, x):
    api.sql("update trip_parties set left_at = now() where call_id = %s", x.theirs.id)
    data = read(api, x.ours, x.a, "boarding")
    assert data["total_count"] == 2 and [p["participant_id"] for p in data["passengers"]] == [x.a.participant, x.b.participant]
    assert [p["display_name"] for p in read(api, x.ours, x.a, "boarding-info")["passengers"]] == ["박서준"]
    check_in(api, x, x.ours, x.a)
    assert events(api, x.theirs.id) == []


def test_boarding_info(api, x):
    api.sql("update members set phone_verified = true where member_id = %s", x.c.id)
    api.sql("update trip_passengers set seat_no = 'REAR_CENTER' where ride_id = %s", x.c.ride)
    assert read(api, x.ours, x.a, "boarding-info") == {
        "vehicle": {"plate_number": x.driver.plate, "model": "쏘나타", "taxi_type": "MEDIUM", "color": "파란색"},
        "passengers": [{"display_name": "박서준", "seat": None, "is_my_party": True, "is_phone_verified": False},
                       {"display_name": "지*", "seat": "REAR_CENTER", "is_my_party": False, "is_phone_verified": True}]}


def test_nothing_of_the_other_party_leaks(api, x):
    check_in(api, x, x.ours, x.a)
    check_in(api, x, x.theirs, x.c)
    phone, = api.sql("select phone from members where member_id = %s", x.c.id)[0]
    for path in ("boarding", "boarding-info", "check-ins"):
        text = json.dumps(read(api, x.ours, x.a, path), ensure_ascii=False)
        assert not [secret for secret in (x.c.name, x.c.id, phone, x.theirs.id, "하차") if secret in text]
        assert (x.c.participant in text) == (path == "boarding")
    to_ours = json.dumps([e[3] for e in events(api, x.ours.id)], ensure_ascii=False)
    assert not [secret for secret in (x.c.name, x.c.id, phone, x.theirs.id, x.c.participant) if secret in to_ours]
    assert not [name for name in ("김윤서", "박서준", "지민호") if name in json.dumps(notices(api, x), ensure_ascii=False)]


def test_nobody_checked_in(api, x):
    assert read(api, x.ours, x.b, "check-ins") == {
        "check_in_id": None, "call_id": x.ours.id, "proposal_id": x.proposal, "checked_at": None, "arrived_count": 0, "total_count": 2,
        "members": [{"participant_id": x.a.participant, "arrived_at": None}, {"participant_id": x.b.participant, "arrived_at": None}]}


def test_check_in(api, x):
    data = check_in(api, x, x.ours, x.a)
    made, checked = api.sql("select checkin_id, checked_at from check_ins where call_id = %s", x.ours.id)[0]
    assert data == {"check_in_id": made, "call_id": x.ours.id, "proposal_id": x.proposal, "checked_at": utc(checked), "arrived_count": 1, "total_count": 2,
                    "members": [{"participant_id": x.a.participant, "arrived_at": utc(checked)}, {"participant_id": x.b.participant, "arrived_at": None}]}
    assert read(api, x.ours, x.b, "check-ins") == data
    assert (status_of(api, x.a), status_of(api, x.b)) == ("CHECKED_IN", "WAITING")
    mine = {"trip_id": x.id, "call_id": x.ours.id, "participant_id": x.a.participant, "arrived_at": utc(checked)}
    assert {k: [e[3] for e in events(api, k)] for k in (x.ours.id, x.theirs.id, x.driver.shift)} == {
        x.ours.id: [mine], x.theirs.id: [{"trip_id": x.id}], x.driver.shift: [mine]}
    assert_versions_match_events(api, x)

    second = check_in(api, x, x.ours, x.b)
    assert (second["check_in_id"], second["checked_at"], second["arrived_count"]) == (made, utc(checked), 2)
    assert read(api, x.theirs, x.c, "check-ins")["arrived_count"] == 0
    assert_versions_match_events(api, x)


def test_checking_in_again_keeps_the_first_time(api, x):
    check_in(api, x, x.ours, x.a)
    api.sql("update check_ins set checked_at = checked_at - interval '1 hour' where call_id = %s", x.ours.id)
    api.sql("update check_in_members set arrived_at = arrived_at - interval '1 hour' where ride_id = %s", x.a.ride)
    before, seen = saved(api, x), read(api, x.ours, x.a, "check-ins")
    assert check_in(api, x, x.ours, x.a) == seen and saved(api, x) == before


def test_same_passenger_at_the_same_time(api, x):
    assert press_together(api, x, x.ours, x.a, x.a, x.a, x.a) == [200] * 4
    checks, members, *_ = saved(api, x)
    assert (len(checks), len(members), len(notices(api, x))) == (1, 1, 3)
    assert_versions_match_events(api, x)


def test_two_passengers_of_a_party_at_the_same_time(api, x):
    assert press_together(api, x, x.ours, x.a, x.b) == [200, 200]
    checks, members, *_ = saved(api, x)
    assert (len(checks), len(members), len(notices(api, x))) == (1, 2, 6)
    assert_versions_match_events(api, x)


def test_two_parties_at_the_same_time(api, x):
    with ThreadPoolExecutor(2) as pool:
        ours, theirs = pool.submit(check_in, api, x, x.ours, x.a), pool.submit(check_in, api, x, x.theirs, x.c)
        assert ours.result()["arrived_count"] == theirs.result()["arrived_count"] == 1
    assert len(notices(api, x)) == 6
    assert_versions_match_events(api, x)


def test_a_new_pickup_needs_a_new_check_in(api, x):
    first = check_in(api, x, x.ours, x.a)
    old = x.proposal
    change_pickup(api, x)
    now = read(api, x.ours, x.a, "check-ins")
    assert (now["check_in_id"], now["proposal_id"], now["checked_at"], now["arrived_count"]) == (None, x.proposal, None, 0)
    assert [p["arrived_at"] for p in read(api, x.ours, x.a, "boarding")["passengers"]] == [None] * 3
    before = saved(api, x)
    check_in(api, x, x.ours, x.a, 409, "PICKUP_CHANGED", proposal_id=old)
    assert saved(api, x) == before and status_of(api, x.a) == "CHECKED_IN"

    second = check_in(api, x, x.ours, x.a)
    assert second["check_in_id"] != first["check_in_id"] and second["arrived_count"] == 1
    checks, members, *_ = saved(api, x)
    assert (len(checks), len(members), len(notices(api, x))) == (2, 2, 6)
    assert read(api, x.ours, x.a, "boarding")["passengers"][0]["arrived_at"] == second["checked_at"]
    assert_versions_match_events(api, x)


def test_an_invalidated_check_in_is_not_used(api, x):
    check_in(api, x, x.ours, x.a)
    api.sql("update check_ins set invalidated_at = now() where call_id = %s", x.ours.id)
    assert read(api, x.ours, x.a, "check-ins")["check_in_id"] is None
    assert read(api, x.ours, x.a, "boarding")["passengers"][0]["arrived_at"] is None
    before = saved(api, x)
    check_in(api, x, x.ours, x.b, 409, "PICKUP_CHANGED")
    assert saved(api, x) == before


@pytest.mark.parametrize("status", ["BOARDED", "ALIGHTED", "NO_SHOW"])
def test_a_processed_passenger_changes_nothing(api, x, status):
    api.sql("update trip_passengers set status = %s where ride_id = %s", status, x.a.ride)
    before = saved(api, x)
    assert check_in(api, x, x.ours, x.a) == read(api, x.ours, x.a, "check-ins")
    assert saved(api, x) == before


@pytest.mark.parametrize("status", ["PIN_VERIFIED", "RECHECK"])
def test_only_waiting_becomes_checked_in(api, x, status):
    api.sql("update trip_passengers set status = %s where ride_id = %s", status, x.a.ride)
    assert check_in(api, x, x.ours, x.a)["arrived_count"] == 1 and status_of(api, x.a) == status


@pytest.mark.parametrize("place", ['"lat": 37.5', '"lng": 127.0', '"lat": 37.5, "lng": null', '"lat": 90.1, "lng": 127', '"lat": 37.5, "lng": -180.1',
                                   '"lat": NaN, "lng": 127', '"lat": 37.5, "lng": NaN', '"lat": Infinity, "lng": 127'])
def test_bad_position_is_refused(api, x, place):
    before = saved(api, x)
    api("POST", f"/customer/calls/{x.ours.id}/check-ins", x.a.token, 400, "INVALID_REQUEST", headers={"Content-Type": "application/json"},
        content=f'{{"proposal_id": "{x.proposal}", {place}}}')
    assert saved(api, x) == before


def test_proposal_is_required(api, x):
    api("POST", f"/customer/calls/{x.ours.id}/check-ins", x.a.token, 400, "INVALID_REQUEST", json={})


def test_position_is_neither_checked_nor_kept(api, x, caplog):
    caplog.set_level("DEBUG")
    data = check_in(api, x, x.ours, x.a, lat=33.123456, lng=126.654321)
    assert data["arrived_count"] == 1
    rows = api.sql("select to_jsonb(c)::text || to_jsonb(m)::text from check_ins c join check_in_members m using (checkin_id) where call_id = %s", x.ours.id)
    api("POST", f"/customer/calls/{x.ours.id}/check-ins", x.a.token, 400, "INVALID_REQUEST", json={"proposal_id": x.proposal, "lat": 33.123456})
    everything = caplog.text + str(rows) + json.dumps([data, notices(api, x)])
    assert "33.123456" not in everything and "126.654321" not in everything


def test_driver_flow_after_check_in(api, x):
    check_in(api, x, x.ours, x.a)
    check_in(api, x, x.ours, x.b)
    check_in(api, x, x.theirs, x.c)
    arrive(api, x)
    start(api, x, 409, "BOARDING_NOT_COMPLETED")
    board(api, x, x.ours, [x.a])
    board(api, x, x.theirs)
    api.sql("update trips set boarding_deadline_at = now() - interval '1 second' where trip_id = %s", x.id)
    absent(api, x, x.ours, [x.b])
    start(api, x)
    assert [status_of(api, p) for p in x.people] == ["BOARDED", "NO_SHOW", "BOARDED"]


def test_checks_again_after_waiting(api, x):
    other = psycopg.connect(api.conn.info.dsn, password=api.conn.info.password)
    other.execute("select 1 from trips where trip_id = %s for update", (x.id,))
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(check_in, api, x, x.ours, x.a, 409, "ASSIGNMENT_NOT_READY")
        time.sleep(0.5)
        assert not waiting.done()
        other.execute("update trip_parties set left_at = now() where call_id = %s", (x.ours.id,))
        other.commit()
        waiting.result()
    other.close()
    assert saved(api, x)[:2] == ([], [])


def test_membership_is_checked_again_after_waiting(api, x):
    before = saved(api, x)
    other = psycopg.connect(api.conn.info.dsn, password=api.conn.info.password)
    other.execute("select 1 from trips where trip_id = %s for update", (x.id,))
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(check_in, api, x, x.ours, x.b, 403, "NOT_CALL_MEMBER")
        time.sleep(0.5)
        assert not waiting.done()
        other.execute("update party_members set invite_status = 'CANCELED' where participant_id = %s", (x.b.participant,))
        other.commit()
        waiting.result()
    other.close()
    assert saved(api, x) == before


def test_membership_change_in_progress_is_waited_for(api, x):
    before = saved(api, x)
    other = psycopg.connect(api.conn.info.dsn, password=api.conn.info.password)
    other.execute("update party_members set invite_status = 'CANCELED' where participant_id = %s", (x.b.participant,))
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(check_in, api, x, x.ours, x.b, 403, "NOT_CALL_MEMBER")
        time.sleep(0.5)
        is_waiting = not waiting.done()
        other.commit()
        waiting.result()
    other.close()
    assert is_waiting and saved(api, x) == before


def test_check_in_needs_my_ride(api, x):
    api.sql("delete from trip_passengers where ride_id = %s", x.b.ride)
    before = saved(api, x)
    check_in(api, x, x.ours, x.b, 409, "ASSIGNMENT_NOT_READY")
    assert saved(api, x) == before
    assert check_in(api, x, x.ours, x.a)["arrived_count"] == 1


def test_boarded_while_checking_in(api, x):
    other = psycopg.connect(api.conn.info.dsn, password=api.conn.info.password)
    other.execute("select 1 from trips where trip_id = %s for update", (x.id,))
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(check_in, api, x, x.ours, x.a)
        time.sleep(0.5)
        assert not waiting.done()
        other.execute("update trip_passengers set status = 'BOARDED' where ride_id = %s", (x.a.ride,))
        other.commit()
        assert waiting.result()["arrived_count"] == 0
    other.close()
    assert status_of(api, x.a) == "BOARDED" and notices(api, x) == []


@pytest.mark.parametrize("path", ["boarding", "boarding-info", "check-ins"])
def test_reads_one_moment(api, x, path, monkeypatch):
    from boarding import riders
    real, before = riders.current, read(api, x.ours, x.a, path)

    async def changed_right_after(conn, call_id):
        trip = await real(conn, call_id)
        api.sql("update trip_parties set left_at = now() where trip_id = %s", x.id)
        api.sql("update trip_passengers set status = 'NO_SHOW', seat_no = 'FRONT' where ride_id = any(%s)", [p.ride for p in x.people])
        return trip
    monkeypatch.setattr(riders, "current", changed_right_after)
    assert read(api, x.ours, x.a, path) == before


def test_reads_are_read_only(api, x, monkeypatch):
    from boarding import riders
    real, seen = riders.current, []

    async def watch(conn, call_id):
        seen.append([(await (await conn.execute(f"show {name}")).fetchone())[0] for name in ("transaction_isolation", "transaction_read_only")])
        return await real(conn, call_id)
    monkeypatch.setattr(riders, "current", watch)
    for path in ("boarding", "boarding-info", "check-ins"):
        read(api, x.ours, x.a, path)
    assert seen == [["repeatable read", "on"]] * 3
