import uuid
from datetime import timedelta
from itertools import count
from types import SimpleNamespace

import pytest
from test_boarding import add, board, person, ride  # noqa: F401
from test_calls import HOUR, call_of, conditions, current, move, now, propose, snapshot, z

KEYS = {"call_id", "mode", "status", "origin", "destination", "headcount", "requested_at", "wait_limit_at", "state_version",
        "condition", "agreed_cap_krw", "trip_id", "end_reason"}
ENDED = ["COMPLETED", "CANCELED", "UNMATCHED", "NO_SHOW"]
numbers = count(640000)


@pytest.fixture(autouse=True)
def detail_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


def detail(api, who, call, status=200, error=None):
    data = api("GET", f"/customer/calls/{call.id}", who.token, status, error)
    assert data is None if error else set(data) == KEYS
    return data


def note(api, call, before, after, reason, at, **kw):
    return add(api, "call_events", call_id=call.id, before_status=before, after_status=after, reason=reason, actor="SYSTEM", occurred_at=at, **kw)


def head_to(api, who, lng, name):
    api.sql("update party_members set dropoff = %s, dropoff_name = %s, dropoff_address = %s where participant_id = %s",
            f"SRID=4326;POINT({lng} 37.4979)", name, f"{name} 주소", who.participant)


def test_waiting_call_has_exactly_what_was_asked(api):
    call = call_of(api, "REQUESTED")
    conditions(api, call)
    head_to(api, call.people[0], 127.0276, "강남역")
    api.sql("update calls set agreed_cap = 0 where call_id = %s", call.id)
    requested_at = api.sql("select requested_at from calls where call_id = %s", call.id)[0][0]
    want = {"call_id": call.id, "mode": "PARTY_ONLY", "status": "REQUESTED",
            "origin": {"name": "잠실", "address": None, "lat": 37.5154, "lng": 127.0731},
            "destination": {"name": "강남역", "address": "강남역 주소", "lat": 37.4979, "lng": 127.0276},
            "headcount": 3, "requested_at": z(requested_at), "wait_limit_at": z(requested_at + timedelta(minutes=15)), "state_version": 0,
            "condition": {"taxi_type": "MEDIUM", "gender_rule": "ANY", "walk_limit_minutes": 10, "wait_limit_minutes": 15,
                          "detour_limit_minutes": 10, "max_size": 4},
            "agreed_cap_krw": 0, "trip_id": None, "end_reason": None}
    assert detail(api, call.people[0], call) == want
    limit = now() + HOUR
    api.sql("update calls set wait_limit_at = %s, agreed_cap = 12000, state_version = 7, version = 3 where call_id = %s", limit, call.id)
    assert detail(api, call.people[0], call) == {**want, "wait_limit_at": z(limit), "agreed_cap_krw": 12000, "state_version": 7}


def test_missing_values_stay_null(api):
    call = call_of(api, "REQUESTED", 3)
    api.sql("update party_members set invite_status = 'PENDING' where participant_id = %s", call.people[2].participant)
    data = detail(api, call.people[0], call)
    assert data["headcount"] == 2
    assert [data[k] for k in ("destination", "wait_limit_at", "condition", "agreed_cap_krw", "trip_id", "end_reason")] == [None] * 6
    conditions(api, call, headcount=1, gender_rule=None, max_size=None, walk_limit=None, wait_limit=None, detour_limit=None)
    data = detail(api, call.people[0], call)
    assert (data["headcount"], data["wait_limit_at"]) == (1, None)
    assert data["condition"] == {"taxi_type": "MEDIUM", "gender_rule": None, "walk_limit_minutes": None, "wait_limit_minutes": None,
                                 "detour_limit_minutes": None, "max_size": None}


def test_each_member_sees_only_their_own_destination(api):
    call = call_of(api, "REQUESTED", 3)
    a, b, c = call.people
    head_to(api, a, 127.0276, "강남역")
    head_to(api, b, 127.049, "선릉역")
    seen = [detail(api, who, call) for who in (a, b, c)]
    assert [(s["destination"]["name"], s["destination"]["lng"]) for s in seen[:2]] == [("강남역", 127.0276), ("선릉역", 127.049)]
    assert "선릉역" not in str(seen[0]) and "강남역" not in str(seen[1]) and seen[2]["destination"] is None
    assert not any(p.id in str(s) or p.participant in str(s) for s in seen for p in call.people)


def test_only_accepted_members_of_this_call(api):
    call, other = call_of(api, "REQUESTED", 2), call_of(api, "REQUESTED")
    member = call.people[1]
    detail(api, member, call)
    for status in ("PENDING", "DECLINED", "CANCELED", "EXPIRED"):
        api.sql("update party_members set invite_status = %s where participant_id = %s", status, member.participant)
        detail(api, member, call, 403, "NOT_CALL_MEMBER")
    detail(api, other.people[0], call, 403, "NOT_CALL_MEMBER")  # 다른 호출의 일행
    detail(api, person(api, "customer"), call, 403, "NOT_CALL_MEMBER")
    detail(api, SimpleNamespace(token=None), call, 401, "UNAUTHORIZED")
    detail(api, person(api, "driver"), call, 401, "UNAUTHORIZED")
    detail(api, call.people[0], SimpleNamespace(id="call_none"), 404, "CALL_NOT_FOUND")
    detail(api, SimpleNamespace(token=None), SimpleNamespace(id="call_none"), 401, "UNAUTHORIZED")


def test_messages(api):
    call, stranger = call_of(api, "REQUESTED"), person(api, "customer")

    def message(who, call_id):
        res = api.client.get(f"/api/v1/customer/calls/{call_id}", headers={"Authorization": f"Bearer {who.token}"})
        return res.status_code, res.json()["message"]
    assert message(call.people[0], call.id) == (200, "호출 상세 조회를 완료했습니다.")
    assert message(stranger, call.id) == (403, "이 호출의 일행만 볼 수 있습니다.")
    assert message(stranger, "call_none") == (404, "호출을 찾을 수 없습니다.")


@pytest.mark.parametrize("status", ENDED)
def test_end_reason_is_the_last_real_change_to_this_status(api, status):
    call, other, at = call_of(api, status), call_of(api, status), now()
    elsewhere = next(s for s in ENDED if s != status)
    assert detail(api, call.people[0], call)["end_reason"] is None
    note(api, call, "REQUESTED", status, "FIRST", at - 5 * HOUR)
    note(api, call, "PROVISIONAL", status, "LAST", at - 4 * HOUR, detail="내부 메모")
    note(api, call, status, status, "SAME_STATUS", at - 3 * HOUR)
    note(api, call, "PROVISIONAL", "REQUESTED", "OTHER_STATUS", at - 2 * HOUR)
    note(api, call, "REQUESTED", elsewhere, "OTHER_END", at - 2 * HOUR)
    note(api, other, "REQUESTED", status, "OTHER_CALL", at - HOUR)
    data = detail(api, call.people[0], call)
    assert (data["status"], data["end_reason"]) == (status, "LAST") and "내부 메모" not in str(data)
    # 마지막 전이에 사유가 없으면 앞의 사유로 채우지 않는다
    note(api, call, "CONFIRMED", status, None, at)
    assert detail(api, call.people[0], call)["end_reason"] is None


def test_end_reason_is_the_last_saved_when_times_are_equal(api):
    at = now()
    for order in (("a", "z"), ("z", "a")):  # event_id의 문자열순이 아니라 저장한 순서를 따른다
        call, tag = call_of(api, "CANCELED"), uuid.uuid4().hex
        for name in order:
            note(api, call, "REQUESTED", "CANCELED", name, at, event_id=f"cev_{tag}{name}")
        assert detail(api, call.people[0], call)["end_reason"] == order[-1]


@pytest.mark.parametrize("status", ["REQUESTED", "PROVISIONAL", "CONFIRMED", "BOARDED"])
def test_call_in_progress_has_no_end_reason(api, status):
    call = call_of(api, status)
    note(api, call, "CONFIRMED", status, "REP_TIMEOUT", now())
    data = detail(api, call.people[0], call)
    assert (data["status"], data["end_reason"], data["trip_id"]) == (status, None, None)


def test_assigned_and_started_trip(api, ride):  # noqa: F811
    x = ride()
    assert [detail(api, p, x.call)["trip_id"] for p in x.people] == [x.trip.id] * 2
    board(api, x, x.people)
    api.sql("update trips set status = 'IN_PROGRESS', started_at = now() where trip_id = %s", x.trip.id)
    data = detail(api, x.people[0], x.call)
    assert (data["status"], data["trip_id"]) == ("BOARDED", x.trip.id)
    api.sql("update calls set status = 'COMPLETED' where call_id = %s", x.call.id)
    assert detail(api, x.people[0], x.call)["trip_id"] is None


def test_old_confirmed_proposal_that_expires_later_does_not_win(api, ride):  # noqa: F811
    x = ride()
    api.sql("update proposals set expires_at = %s where proposal_id = (select final_proposal_id from trips where trip_id = %s)", now() + 9 * HOUR, x.trip.id)
    new = move(api, x.call)
    propose(api, x.call, "CONFIRMED", now() + 12 * HOUR)
    assert detail(api, x.people[0], x.call)["trip_id"] == new.id != x.trip.id


@pytest.mark.parametrize("status", ["CANCELED", "COMPLETED", "INTERRUPTED"])
def test_trip_that_is_over_is_not_shown(api, ride, status):  # noqa: F811
    x = ride()
    api.sql("update trips set status = %s where trip_id = %s", status, x.trip.id)
    assert detail(api, x.people[0], x.call)["trip_id"] is None


def test_left_or_mismatched_trip_is_not_shown(api, ride):  # noqa: F811
    x = ride()
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.trip.party)
    assert detail(api, x.people[0], x.call)["trip_id"] is None
    api.sql("update trip_parties set left_at = null where trip_party_id = %s", x.trip.party)
    assert detail(api, x.people[0], x.call)["trip_id"] == x.trip.id
    another = propose(api, x.call, "CONFIRMED")
    api.sql("update trip_parties set accepted_proposal_id = %s where trip_party_id = %s", another, x.trip.party)
    assert detail(api, x.people[0], x.call)["trip_id"] is None


def test_provisional_hold_is_not_an_assignment(api, ride):  # noqa: F811
    call = call_of(api, "PROVISIONAL")
    held = propose(api, call, "HELD")
    api.sql("update calls set active_proposal_id = %s where call_id = %s", held, call.id)
    assert detail(api, call.people[0], call)["trip_id"] is None
    # 확정이어도 실제 운행이 없으면 추론하지 않는다. 점유는 PROVISIONAL에서만 가질 수 있어 함께 비운다
    api.sql("update calls set status = 'CONFIRMED', active_proposal_id = null where call_id = %s", call.id)
    assert detail(api, call.people[0], call)["trip_id"] is None
    x = ride()
    api.sql("update calls set status = 'PROVISIONAL' where call_id = %s", x.call.id)
    assert detail(api, x.people[0], x.call)["trip_id"] is None


def test_reading_uses_one_query_and_changes_nothing(api, ride, monkeypatch):  # noqa: F811
    from calls import detail as module
    x, late, ended, asked, read = ride(), call_of(api, "PROVISIONAL"), call_of(api, "CANCELED"), [], module.row
    propose(api, late, expires_at=now() - HOUR)  # 만료된 제안도 정리하지 않는다
    note(api, ended, "REQUESTED", "CANCELED", "CUSTOMER_CANCELED", now())

    async def counted(conn, query, *values):
        asked.append(query)
        return await read(conn, query, *values)
    monkeypatch.setattr(module, "row", counted)
    calls, stranger = (x.call, late, ended), person(api, "customer")
    before = [snapshot(api, c) for c in calls]
    for call in calls:
        detail(api, call.people[0], call)
        detail(api, stranger, call, 403, "NOT_CALL_MEMBER")
    assert [snapshot(api, c) for c in calls] == before and len(asked) == 2 * len(calls)


def test_current_is_not_read_as_a_call_id(api, ride):  # noqa: F811
    assert current(api, person(api, "customer")) is None
    x = ride()
    seen, data = current(api, x.people[0]), detail(api, x.people[0], x.call)
    assert {k: data[k] for k in seen["call"]} == seen["call"] and data["trip_id"] == seen["trip"]["trip_id"]
