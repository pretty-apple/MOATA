import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import psycopg
import pytest
from test_boarding import events, key
from test_trips import absent, arrive, board, make_trip, segments, start, version
from test_trips import snapshot as trip_snapshot

TAKE = "TAKE_OVER_REPRESENTATIVE"
UNAVAILABLE = (409, "RECOVERY_OPTION_UNAVAILABLE")


def shown(api, call, who, status=200, error=None):
    return api("GET", f"/customer/calls/{call.id}/recovery-options", who.token, status, error)


def body_of(api, call, decision=TAKE, **kw):
    state_version, cap = api.sql("select state_version, agreed_cap from calls where call_id = %s", call.id)[0]
    left = api.sql("select count(*) from trip_passengers where trip_party_id = %s and status not in ('NO_SHOW', 'ALIGHTED')", call.party)[0][0]
    confirmed = {} if decision in ("REMATCH", "FREE_CANCEL") else {"confirmed_headcount": left, "confirmed_cap_krw": cap}
    return {"decision": decision, "state_version": state_version, **confirmed, **kw}


def choose(api, call, who, status=200, error=None, body=None, headers=None, **kw):
    return api("POST", f"/customer/calls/{call.id}/recovery-decisions", who.token, status, error,
               json=body or body_of(api, call, **kw), headers=headers or key())


def snapshot(api, x):
    return [*trip_snapshot(api, x),
            api.sql("select y::text from trip_parties y where trip_id = %s order by trip_party_id", x.id),
            api.sql("select m::text from party_members m where party_id = any(%s) order by participant_id", [c.party_id for c in x.calls]),
            api.sql("select count(*) from idempotency_keys")]


def make(api, *parties):
    x = make_trip(api, *parties)
    for call in x.calls:
        call.party_id = api.sql("select party_id from calls where call_id = %s", call.id)[0][0]
    arrive(api, x)
    return x


def waiting_for_takeover(api, *parties, others="board"):
    x = make(api, *(parties or ([2, 3], [4])))
    call = x.calls[0]
    if others == "board":
        for other in x.calls[1:]:
            board(api, x, other)
    board(api, x, call, call.people[1:])
    absent(api, x, call, call.people[:1])
    x.old, x.new = call.people[:2]
    return x, call


def leave(api, call):
    api.sql("update calls set status = 'CANCELED' where call_id = %s", call.id)
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", call.party)


def representative(api, call):
    return api.sql("select current_rep_id from trip_parties where trip_party_id = %s", call.party)[0][0]


def changes(api, x):
    return api.sql("select ride_id, reason, actor from trip_events where trip_id = %s and event_type = 'REPRESENTATIVE_CHANGED'", x.id)


def refuse(api, x, call, who, status, error, **kw):
    before = snapshot(api, x)
    choose(api, call, who, status, error, **kw)
    assert snapshot(api, x) == before


def test_takes_over_and_the_driver_can_start(api):
    x, call = waiting_for_takeover(api)
    start(api, x, 409, "REPRESENTATIVE_NOT_CONFIRMED")
    seen = shown(api, call, x.new)
    assert (seen["situation"], seen["options"], seen["remaining_passenger_count"], seen["party_fare_cap_krw"]) == (
        "REPRESENTATIVE_NO_SHOW", [TAKE], 1, None)
    roles = api.sql("select participant_id, role, pool_consent_at from party_members where party_id = %s order by 1", call.party_id)
    call_version, shift_version = seen["state_version"], version(api, x)
    count = len(events(api, call.id, x.driver.shift))

    data = choose(api, call, x.new)
    assert data == {"call_id": call.id, "trip_id": x.id, "decision": TAKE, "call_status": "BOARDED",
                    "representative_participant_id": x.new.participant, "state_version": call_version + 1}
    assert representative(api, call) == x.new.participant
    assert changes(api, x) == [(x.new.ride, x.old.participant, "CUSTOMER")]
    assert api.sql("select participant_id, role, pool_consent_at from party_members where party_id = %s order by 1", call.party_id) == roles

    told = events(api, call.id, x.driver.shift)[count:]
    assert [e[:3] for e in told] == [("boarding.updated", "CALL", call_version + 1), ("boarding.updated", "SHIFT", shift_version + 1)]
    assert version(api, x) == shift_version + 1
    before = [e for e in events(api, call.id)[:-1] if e[0] == "boarding.updated"][-1][3]
    assert told[0][3] == told[1][3] == before

    after = shown(api, call, x.new)
    assert (after["situation"], after["options"], after["state_version"]) == ("NONE", [], data["state_version"])
    start(api, x)
    assert segments(api, x)[0][4] == 2


@pytest.mark.parametrize("case", ["대표 미처리", "대표 탑승", "본인 미탑승", "본인이 이전 대표", "일행 미처리", "출발 뒤"])
def test_who_cannot_take_over(api, case):
    x = make(api, [2, 3, 4])
    call = x.calls[0]
    a, b, c = call.people
    who = b
    if case == "대표 미처리":
        board(api, x, call, [b, c])
    elif case == "대표 탑승":
        board(api, x, call)
    elif case == "본인 미탑승":
        board(api, x, call, [c])
        absent(api, x, call, [a, b])
    elif case == "일행 미처리":
        board(api, x, call, [b])
        absent(api, x, call, [a])
    else:
        board(api, x, call, [b, c])
        absent(api, x, call, [a])
        if case == "본인이 이전 대표":
            who = a
        else:
            api.sql("update trips set status = 'IN_PROGRESS' where trip_id = %s", x.id)
    seen = shown(api, call, who)
    is_absent = case not in ("대표 미처리", "대표 탑승")
    assert (seen["situation"], seen["options"]) == ("REPRESENTATIVE_NO_SHOW" if is_absent else "NONE", [])
    refuse(api, x, call, who, *UNAVAILABLE)


@pytest.mark.parametrize("status", ["CHECKED_IN", "PIN_VERIFIED", "RECHECK"])
def test_waits_until_everyone_in_the_party_is_settled(api, status):
    x, call = waiting_for_takeover(api, [2, 3, 4])
    api.sql("update trip_passengers set status = %s where ride_id = %s", status, call.people[2].ride)
    refuse(api, x, call, x.new, *UNAVAILABLE)
    absent(api, x, call, call.people[2:])
    choose(api, call, x.new)


@pytest.mark.parametrize("is_other_riding", [True, False], ids=["다른 일행이 탐", "운행 끝남"])
def test_a_party_that_never_came_has_no_assignment(api, is_other_riding):
    x = make(api, *([[2, 3], [4]] if is_other_riding else [[2, 3]]))
    call = x.calls[0]
    if is_other_riding:
        board(api, x, x.calls[1])
    absent(api, x, call, call.people)
    assert api.sql("select status from trips where trip_id = %s", x.id) == [("ASSIGNED" if is_other_riding else "CANCELED",)]
    shown(api, call, call.people[1], 409, "ASSIGNMENT_NOT_READY")
    refuse(api, x, call, call.people[1], 409, "ASSIGNMENT_NOT_READY")


def test_other_people_see_no_call(api):
    x, call = waiting_for_takeover(api)
    stranger = x.calls[1].people[0]
    shown(api, call, stranger, 404, "CALL_NOT_FOUND")
    refuse(api, x, call, stranger, 404, "CALL_NOT_FOUND")
    refuse(api, x, SimpleNamespace(id="call_x"), x.new, 404, "CALL_NOT_FOUND", body=body_of(api, call))


def test_the_old_choice_does_not_block(api):
    x = make(api, [2, 3], [4])
    call, other = x.calls
    old, new = call.people
    leave(api, other)
    api.sql("update calls set agreed_cap = 15800 where call_id = %s", call.id)
    seen = shown(api, call, old)
    assert (seen["situation"], seen["options"]) == ("OTHER_PARTY_CANCELED", ["DEPART_WITH_REMAINING", "FREE_CANCEL"])
    assert choose(api, call, old, decision="DEPART_WITH_REMAINING") == {
        "call_id": call.id, "trip_id": x.id, "decision": "DEPART_WITH_REMAINING", "call_status": "CONFIRMED"}
    board(api, x, call, [new])
    absent(api, x, call, [old])
    seen = shown(api, call, new)
    assert (seen["situation"], seen["options"], seen["party_fare_cap_krw"]) == ("REPRESENTATIVE_NO_SHOW", [TAKE], 15800)
    choose(api, call, new)
    assert representative(api, call) == new.participant
    assert shown(api, call, new)["situation"] == "OTHER_PARTY_CANCELED"
    start(api, x)


@pytest.mark.parametrize("other", ["취소", "탑승", "미처리"])
def test_the_other_party_does_not_matter(api, other):
    x, call = waiting_for_takeover(api, [2, 3], [4], others="board" if other == "탑승" else None)
    if other == "취소":
        leave(api, x.calls[1])
    assert shown(api, call, x.new)["options"] == [TAKE]
    choose(api, call, x.new)
    if other == "미처리":
        start(api, x, 409, "BOARDING_NOT_COMPLETED")
        board(api, x, x.calls[1])
    start(api, x)


def test_free_cancel_still_belongs_to_the_representative(api):
    x = make(api, [2, 3], [4])
    call = x.calls[0]
    leave(api, x.calls[1])
    refuse(api, x, call, call.people[1], 403, "NOT_CALL_REPRESENTATIVE", decision="FREE_CANCEL")
    refuse(api, x, call, call.people[0], *UNAVAILABLE, decision="REMATCH")
    assert choose(api, call, call.people[0], decision="FREE_CANCEL") == {
        "call_id": call.id, "trip_id": x.id, "decision": "FREE_CANCEL", "call_status": "CANCELED"}


@pytest.mark.parametrize("cap", [15800, None])
def test_confirms_the_people_and_the_cap(api, cap):
    x, call = waiting_for_takeover(api)
    api.sql("update calls set agreed_cap = %s where call_id = %s", cap, call.id)
    refuse(api, x, call, x.new, *UNAVAILABLE, confirmed_headcount=2)
    refuse(api, x, call, x.new, *UNAVAILABLE, confirmed_cap_krw=15900)
    refuse(api, x, call, x.new, *UNAVAILABLE, confirmed_cap_krw=None if cap else 0)
    body = body_of(api, call)
    for field in ("confirmed_headcount", "confirmed_cap_krw"):
        refuse(api, x, call, x.new, 400, "INVALID_REQUEST", body={k: v for k, v in body.items() if k != field})
    for bad in ({"confirmed_headcount": None}, {"confirmed_headcount": True}, {"confirmed_cap_krw": "15800"}, {"confirmed_cap_krw": False}):
        refuse(api, x, call, x.new, 400, "INVALID_REQUEST", body={**body, **bad})
    choose(api, call, x.new)


def test_the_other_choices_keep_their_input_rules(api):
    x = make(api, [2, 3], [4])
    call = x.calls[0]
    leave(api, x.calls[1])
    refuse(api, x, call, call.people[0], 400, "INVALID_REQUEST", decision="DEPART_WITH_REMAINING", confirmed_cap_krw=None)
    for decision in ("REMATCH", "FREE_CANCEL"):
        for extra in ({"confirmed_headcount": 2, "confirmed_cap_krw": 15800}, {"confirmed_headcount": 2}, {"confirmed_cap_krw": None}):
            refuse(api, x, call, call.people[0], 400, "INVALID_REQUEST", decision=decision, **extra)


def test_an_old_version_is_told_first(api):
    x, call = waiting_for_takeover(api, [2, 3, 4])
    old = body_of(api, call)["state_version"] - 1
    refuse(api, x, call, x.old, 409, "STATE_VERSION_CONFLICT", state_version=old)
    refuse(api, x, call, x.new, 409, "STATE_VERSION_CONFLICT", state_version=old, confirmed_headcount=9)


@contextmanager
def queued(api):
    """배차 잠금을 쥐고 요청을 하나씩 줄 세운 뒤 한꺼번에 푼다."""
    done, threads = {}, []

    def send(name, path, token, body, headers=None):
        def go():
            res = api.client.post("/api/v1" + path, headers={"Authorization": f"Bearer {token}", **(headers or key())}, json=body)
            done[name] = (res.status_code, res.json()["error"], res.json()["data"])
        threads.append(threading.Thread(target=go))
        threads[-1].start()
        for _ in range(200):
            if api.sql("select count(*) from pg_locks where locktype = 'advisory' and not granted"
                       " and database = (select oid from pg_database where datname = current_database())")[0][0] == len(threads):
                return
            time.sleep(0.05)
        raise AssertionError(f"{name} 요청이 잠금을 기다리지 않는다")

    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as holder:
        holder.execute("select pg_advisory_xact_lock(2, 1)")
        try:
            yield SimpleNamespace(send=send, done=done)
        finally:
            holder.rollback()
            for t in threads:
                t.join(20)


def test_only_one_of_two_becomes_the_representative(api):
    x, call = waiting_for_takeover(api, [2, 3, 4])
    body, path = body_of(api, call), f"/customer/calls/{call.id}/recovery-decisions"
    with queued(api) as q:
        for who in call.people[1:]:
            q.send(who.participant, path, who.token, body)
    first, second = (q.done[p.participant] for p in call.people[1:])
    assert first[0] == 200 and second[:2] == (409, "STATE_VERSION_CONFLICT")
    assert representative(api, call) == call.people[1].participant and len(changes(api, x)) == 1
    refuse(api, x, call, call.people[2], *UNAVAILABLE)


@pytest.mark.parametrize("first", ["이어받기", "출발"])
def test_takeover_and_start_at_the_same_time(api, first):
    x, call = waiting_for_takeover(api)
    requests = {"이어받기": (f"/customer/calls/{call.id}/recovery-decisions", x.new.token, body_of(api, call)),
                "출발": (f"/driver/trips/{x.id}/start", x.driver.token, {"state_version": version(api, x)})}
    with queued(api) as q:
        for name in sorted(requests, key=lambda n: n != first):
            q.send(name, *requests[name])
    assert q.done["이어받기"][0] == 200
    assert q.done["출발"][:2] == (409, "STATE_VERSION_CONFLICT" if first == "이어받기" else "REPRESENTATIVE_NOT_CONFIRMED")
    assert api.sql("select status from trips where trip_id = %s", x.id) == [("ASSIGNED",)]
    start(api, x)


def test_the_same_key_gives_the_same_answer(api):
    x, call = waiting_for_takeover(api)
    body, headers = body_of(api, call), key()
    done = choose(api, call, x.new, body=body, headers=headers)
    before = snapshot(api, x)
    assert choose(api, call, x.new, body=body, headers=headers) == done
    choose(api, call, x.new, 409, "IDEMPOTENCY_KEY_REUSED", body={**body, "confirmed_headcount": 2}, headers=headers)
    assert snapshot(api, x) == before and len(changes(api, x)) == 1


def test_the_same_key_twice_at_once(api):
    x, call = waiting_for_takeover(api)
    path, body, headers = f"/customer/calls/{call.id}/recovery-decisions", body_of(api, call), key()
    answers = []

    def go():
        answers.append(api.client.post("/api/v1" + path, headers={"Authorization": f"Bearer {x.new.token}", **headers}, json=body).json())
    threads = [threading.Thread(target=go) for _ in range(3)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert len(answers) == 3 and all(a["error"] is None and a == answers[0] for a in answers) and len(changes(api, x)) == 1


@pytest.mark.parametrize("broken", ["CALL", "SHIFT"])
def test_a_failure_leaves_nothing(api, monkeypatch, broken):
    from dispatch import repository
    x, call = waiting_for_takeover(api)
    before, headers, emit = snapshot(api, x), key(), repository.emit

    async def fail(conn, type, scope, *a):
        await emit(conn, type, scope, *a)
        if scope == broken:
            raise RuntimeError("저장 실패")
    monkeypatch.setattr(repository, "emit", fail)
    choose(api, call, x.new, 500, "INTERNAL_SERVER_ERROR", headers=headers)
    assert snapshot(api, x) == before
    monkeypatch.setattr(repository, "emit", emit)
    choose(api, call, x.new, headers=headers)
    assert representative(api, call) == x.new.participant and len(changes(api, x)) == 1
