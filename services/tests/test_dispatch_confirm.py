"""기사 수락과 운행 확정. 수락·운행·예약·근무·알림이 함께 저장되거나 함께 남지 않는다. 실제 Postgres가 있어야 돈다 (DATABASE_URL)."""
import asyncio
import copy
import os
import time
import uuid
from types import SimpleNamespace

import pytest
from test_dispatch_proposal import (  # noqa: F401
    leave_by,
    linked,
    reply,
    state,
    to_proposed,
)
from test_dispatch_requests import (
    UNSENT,
    agree,
    answer,
    ask,
    attempts,
    cars,
    consume,
    decline,
    to_requested,
)
from test_dispatch_store import (  # noqa: F401
    BOTH,
    ask_quote,
    dsn,
    hold_alone,
    race,
    register,
    run,
    settle,
    w,
)

from core.http import ApiError, utc_z
from core.pin import boarding_pin
from dispatch import repository as repo
from dispatch import service
from dispatch.finalize import EvidenceStale
from matching import proposals

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
CONFIRMED = {"C-1042": "CONFIRMED", "C-1043": "CONFIRMED"}


def assert_no_trip(w):  # noqa: F811
    """운행이 없고 이 제안이 쥔 것이 한 번만 풀렸다."""
    assert w.count("trips") == w.count("trip_stops") == w.count("trip_parties") == w.count("trip_events") == 0
    assert w.count("reservations", "status <> 'RELEASED'") == w.count("dispatch_member_holds") == w.count("driver_requests", "closed_at is null") == 0
    assert w.statuses() == BOTH and w.sql("select duty_status from shifts where shift_id = 'S-V1'") == [("ONLINE",)]
    assert w.count("call_events", "after_status = 'REQUESTED'") == 2 and w.events("dispatch.assigned") == []
    assert w.count("calls", "agreed_cap is not null") == 0


def test_j17_from_the_choice_to_one_trip(w):  # noqa: F811
    to_requested(w)
    done = answer(w, "V1")
    trip = w.one("select trip_id from trips")
    assert (done["outcome"], done["data"]) == ("APPLIED", {"proposal_status": "CONFIRMED", "trip_id": trip})
    assert state(w) == ("CONFIRMED", None) and w.statuses() == CONFIRMED and attempts(w) == [(1, "D-V1", "ACCEPTED", "ACCEPTED")]
    assert w.sql("select status, boarding_deadline_at, shift_id, assigned_at from trips") == [("ASSIGNED", None, "S-V1", w.at("13:04:26"))]
    assert (w.count("trip_parties", "left_at is null"), w.count("trip_passengers", "status = 'WAITING'"), w.count("dispatch_member_holds")) == (2, 3, 0)
    assert w.sql("select status from reservations") == [("RESERVED",)] and w.sql("select duty_status from shifts") == [("ASSIGNED",)]
    assert w.sql("select active_proposal_id, agreed_cap from calls order by call_id") == [
        (None, f["offered_cap_krw"]) for f in sorted(w.quote()["parties"], key=lambda f: f["call_id"])]
    assert asyncio.run(proposals.read_dispatch(w.member("P2"), "C-1042"))["dispatch_status"] == "ASSIGNED"
    assert settle(w) == 0 and consume(w) is None


def test_everyone_gets_off_at_their_own_stop(w, monkeypatch):  # noqa: F811
    monkeypatch.setenv("JWT_SECRET", "a" * 32)  # PIN을 만드는 값이다
    to_requested(w)
    answer(w, "V1")
    stops = w.sql("select sequence, kind, status, arrived_at from trip_stops order by sequence")
    plan = w.one("select snapshot->'route_plan'->'stops' from dispatch_context")
    assert stops == [(1, "PICKUP", "PLANNED", None), *[(n, "DROPOFF", "PLANNED", None) for n in range(2, len(plan) + 2)]]
    order = {p: n for n, stop in enumerate(plan, 2) for p in stop["alight"]}
    found = w.sql("select p.participant_id, u.sequence, d.sequence from trip_passengers p join trip_stops u on u.stop_id = p.pickup_stop_id"
                  " join trip_stops d on d.stop_id = p.dropoff_stop_id")
    assert sorted(found) == sorted((p, 1, n) for p, n in order.items())
    pins = w.sql("select pin_ref, current_rep_id from trip_parties join calls using (call_id) order by call_id")
    assert [rep for _, rep in pins] == ["P2", "P3"] and pins[0][0] != pins[1][0] and all(len(boarding_pin(pin)) == 4 for pin, _ in pins)


def test_only_the_driver_sees_the_stops(w):  # noqa: F811
    to_requested(w)
    answer(w, "V1")
    events = w.events("dispatch.assigned")
    assert sorted((e[1], e[2]) for e in events) == [("CALL", "C-1042"), ("CALL", "C-1043"), ("SHIFT", "S-V1")]
    mine, = [e[4] for e in events if e[1] == "SHIFT"]
    saved = w.sql("select stop_id, sequence, kind, name, st_y(location::geometry), st_x(location::geometry), eta from trip_stops order by sequence")
    assert [tuple(s[k] for k in ("stop_id", "sequence", "kind", "name", "lat", "lng")) for s in mine["stops"]] == [row[:-1] for row in saved]
    assert [s["eta"] for s in mine["stops"]] == [utc_z(row[-1]) for row in saved]
    for shown in (e[4] for e in events if e[1] == "CALL"):
        assert "stops" not in shown and not any(s["stop_id"] in str(shown) or s["name"] in str(shown) for s in mine["stops"][1:])
        assert shown["vehicle"]["plate_number"] == w.one("select plate_shown from trips") and shown["boarding_deadline_at"] is None
        assert shown["driver"]["display_name"] == "김**"


def test_accepting_twice_makes_one_trip(w):  # noqa: F811
    to_requested(w)
    key = uuid.uuid4()
    done = race(w, answer(w, "V1", key=key, step=True), answer(w, "V1", key=key, step=True), answer(w, "V1", step=True))
    assert not [d for d in done if isinstance(d, Exception)], done
    applied = next(d for d in done if d["outcome"] == "APPLIED")
    assert all(d["data"]["trip_id"] == applied["data"]["trip_id"] for d in done)
    assert (w.count("trips"), w.count("reservations", "status = 'RESERVED'"), len(w.events("dispatch.assigned"))) == (1, 1, 3)


def test_same_key_with_another_answer_is_refused(w):  # noqa: F811
    to_requested(w)
    key = uuid.uuid4()
    answer(w, "V1", key=key)
    with pytest.raises(ApiError) as e:
        answer(w, "V1", decision="REJECTED", key=key)
    assert e.value.error == "IDEMPOTENCY_KEY_REUSED"
    assert answer(w, "V1", decision="REJECTED")["error"] == "DECISION_CONFLICT" and w.statuses() == CONFIRMED


@pytest.mark.parametrize("is_accept_first", [True, False], ids=["수락 먼저", "거절 먼저"])
def test_accept_and_decline_at_once_leave_one(w, is_accept_first):  # noqa: F811
    to_requested(w)
    steps = [answer(w, "V1", step=True), decline(w, "V1", step=True)]
    first, second = race(w, *(steps if is_accept_first else steps[::-1]))
    assert first["outcome"] == "APPLIED" and second["error"] == "DECISION_CONFLICT"
    assert w.count("trips") == int(is_accept_first) and w.count("driver_requests", "decision is not null") == 1


def test_earlier_driver_cannot_take_the_next_turn(w):  # noqa: F811
    cars(w, "V2")
    to_requested(w)
    decline(w, "V1")
    ask(w, 1)
    with pytest.raises(ApiError) as e:
        answer(w, "V1", 2)
    assert e.value.error == "NOT_REQUESTED_DRIVER"
    assert answer(w, "V1")["error"] == "DECISION_CONFLICT" and w.count("trips") == 0
    assert answer(w, "V2", 2)["outcome"] == "APPLIED" and w.sql("select shift_id from trips") == [("S-V2",)]


# --- 마감

def test_accepting_exactly_at_the_deadline_is_late(w):  # noqa: F811
    to_requested(w)
    w.set("13:04:41")
    assert answer(w, "V1")["error"] == "ATTEMPT_EXPIRED" and attempts(w) == [(1, "D-V1", None, "TIMEOUT")]
    assert w.count("trips") == 0 and state(w) == ("DRIVER_PENDING", None)


def test_waiting_for_the_lock_past_the_deadline_is_late(w):  # noqa: F811
    to_requested(w)
    done, = race(w, answer(w, "V1", step=True), meanwhile=lambda: w.set("13:04:41"))
    assert done["error"] == "ATTEMPT_EXPIRED" and w.count("trips") == 0


def test_answer_sent_before_this_turn_does_not_count(w):  # noqa: F811
    to_requested(w)
    assert answer(w, "V1", started=time.monotonic() - 5)["error"] == "STALE_ATTEMPT"
    assert attempts(w) == [(1, "D-V1", None, None)] and answer(w, "V1")["outcome"] == "APPLIED"


@pytest.mark.parametrize("decision", ["ACCEPTED", "REJECTED"])
@pytest.mark.parametrize("is_late_before, seconds_ago, slow_reads, outcome", [
    (False, 1, 1, "APPLIED"), (True, 1, 1, "APPLIED"), (False, 3, 1, "REJECTED"), (True, 3, 1, "REJECTED"),
    (False, 1, 3, None), (True, 1, 3, "APPLIED"), (False, 3, 3, "REJECTED"), (True, 3, 3, None)],
    ids=["제때·답이 늦음", "제때·요청이 늦음", "이른 답·답이 늦음", "이른 답·요청이 늦음",
         "제때·계속 답이 늦음", "제때·계속 요청이 늦음", "이른 답·계속 답이 늦음", "이른 답·계속 요청이 늦음"])
def test_slow_clock_reading_does_not_decide_the_answer(w, monkeypatch, decision, is_late_before, seconds_ago, slow_reads, outcome):  # noqa: F811
    """13:04:26에 열린 차례의 답을 13:04:28에 처리한다. DB 시계 조회가 2초씩 걸려 앞뒤를 가릴 수 없으면 아무것도 남기지 않는다."""
    to_requested(w)
    w.set("13:04:28")
    clock, passed, reads, key = repo.clock, [0], [0], uuid.uuid4()

    def wait():
        passed[0] += 2
        w.set(f"13:04:{28 + passed[0]}")

    async def slow(conn):
        reads[0] += 1
        is_slow = reads[0] <= slow_reads
        if is_slow and is_late_before:
            wait()
        now = await clock(conn)
        if is_slow and not is_late_before:
            wait()
        return now
    before = w.events()
    with monkeypatch.context() as m:
        m.setattr(repo, "clock", slow)
        m.setattr(service, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + passed[0]))
        if outcome:
            done = answer(w, "V1", decision=decision, key=key, started=time.monotonic() - seconds_ago)
            assert (done["outcome"], done["error"]) == (outcome, None if outcome == "APPLIED" else "STALE_ATTEMPT")
            assert w.count("driver_requests", "decision is null") == int(outcome != "APPLIED")
            assert w.count("trips") == int(outcome == "APPLIED" and decision == "ACCEPTED")
            return
        with pytest.raises(EvidenceStale):
            answer(w, "V1", decision=decision, key=key, started=time.monotonic() - seconds_ago)
    assert attempts(w) == [(1, "D-V1", None, None)] and w.count("trips") == 0 and w.events() == before
    assert w.count("idempotency_keys", "key = %s", key) == 0
    assert answer(w, "V1", decision=decision, key=key, started=time.monotonic())["outcome"] == "APPLIED"


def test_hold_that_ends_while_saving_leaves_no_trip(w, monkeypatch):  # noqa: F811
    """운행을 저장하는 사이 전체 마감이 됐다. 저장한 것을 모두 되돌리고 확보를 푼다."""
    to_requested(w)
    note = repo.note

    async def slow(conn, p, kind, *args, **kwargs):
        await note(conn, p, kind, *args, **kwargs)
        if kind == "CONFIRMED":
            w.set("13:05:32")
    monkeypatch.setattr(repo, "note", slow)
    assert answer(w, "V1")["error"] == "RECHECK_FAILED"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and w.count("dispatch_events", "kind = 'CONFIRMED'") == 0
    assert_no_trip(w)


@pytest.mark.parametrize("clock, is_saved", [("13:04:30", True), ("13:04:31", False)], ids=["딱 그 시각", "1초 뒤"])
def test_trip_that_can_no_longer_be_walked_to_is_not_saved(w, monkeypatch, clock, is_saved):  # noqa: F811
    """전체 마감은 남았지만 저장하는 사이 걸어서 닿을 수 없게 됐다."""
    to_requested(w)
    leave_by(w, "13:04:30")
    note = repo.note

    async def slow(conn, p, kind, *args, **kwargs):
        await note(conn, p, kind, *args, **kwargs)
        if kind == "CONFIRMED":
            w.set(clock)
    monkeypatch.setattr(repo, "note", slow)
    done = answer(w, "V1")
    if is_saved:
        assert done["outcome"] == "APPLIED" and w.count("trips") == 1
        return
    assert done["error"] == "RECHECK_FAILED" and state(w) == ("CLOSED", "RECHECK_FAILED")
    assert attempts(w) == [(1, "D-V1", "ACCEPTED", "ACCEPTED")] and w.events("dispatch.assigned") == []
    assert w.sql("select reason from dispatch_events where kind = 'CLOSED'") == [("PICKUP_UNREACHABLE",)] * 2
    assert_no_trip(w)


@pytest.mark.parametrize("phase, clock, is_saved", [
    ("NEARBY", "13:04:30", True), ("NEARBY", "13:04:31", False), ("INBOUND", "13:04:31", True), ("WAITING", "13:04:31", True)],
    ids=["딱 그 시각", "1초 뒤", "오는 중", "지점 대기"])
def test_car_that_can_no_longer_arrive_is_not_saved(w, monkeypatch, phase, clock, is_saved):  # noqa: F811
    """13:04:25에 계산한 도착이 승차 시각 5초 전이다. 아직 출발하지 않은 차만 저장이 늦어진 만큼 늦게 닿는다."""
    agree(w)
    if phase != "WAITING":
        w.sql("update dispatch_presence set phase = %s, zone_id = %s, arrived_at = null where shift_id = 'S-V1'", phase, "B" if phase == "INBOUND" else None)
    supply = w.supply({("V1", "B"): "13:14:55"})
    assert consume(w, supply) == w.pid()
    note = repo.note

    async def slow(conn, p, kind, *args, **kwargs):
        await note(conn, p, kind, *args, **kwargs)
        if kind == "CONFIRMED":
            w.set(clock)
    monkeypatch.setattr(repo, "note", slow)
    done = answer(w, "V1", supply=supply)
    if is_saved:
        assert done["outcome"] == "APPLIED" and w.count("trips") == 1
        return
    assert done["error"] == "RECHECK_FAILED" and state(w) == ("CLOSED", "RECHECK_FAILED")
    assert w.sql("select reason from dispatch_events where kind = 'CLOSED'") == [("ETA_LATE",)] * 2
    assert_no_trip(w)


# --- 마지막 재검사

@pytest.mark.parametrize("change", [
    "update zones set status = 'CLOSED' where zone_id = 'B'", "update bays set status = 'CLOSED' where bay_id = 'B-3'",
    "update registrations set capacity = 2 where vehicle_id = 'V1'", "update offer_parties set pooled_est = pooled_est + 1 where call_id = 'C-1042'",
    "update calls set version = version + 1 where call_id = 'C-1042'", "delete from dispatch_member_holds where member_id = 'M-P1'",
    "update drivers set status = 'SUSPENDED' where driver_id = 'D-V1'",
    "update dispatch_events set version = 2 where kind = 'REP_ACCEPTED' and call_id = 'C-1042'",
    "update offer_parties set reply_receipt = null where call_id = 'C-1042'",
    "update proposals set route_plan = jsonb_set(route_plan, '{duration_seconds}', '1')"],
    ids=["구역", "칸", "좌석", "요금", "조건", "회원", "기사", "동의 이력", "영수증", "보인 경로"])
def test_failed_recheck_makes_no_trip(w, change):  # noqa: F811
    to_requested(w)
    before = w.one("select count(*) from call_events where after_status = 'REQUESTED'")
    w.sql(change)
    done = answer(w, "V1")
    assert (done["outcome"], done["error"]) == ("REJECTED", "RECHECK_FAILED") and before == 0
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and attempts(w) == [(1, "D-V1", "ACCEPTED", "ACCEPTED")]
    assert [e[4]["reason"] for e in w.events("dispatch.request_closed")] == ["RECHECK_FAILED"] and len(w.events("dispatch.failed")) == 2
    assert_no_trip(w)
    again = answer(w, "V1")
    assert (again["outcome"], again["error"]) == ("REPLAY", "RECHECK_FAILED") and settle(w) == 0


def test_changed_route_cost_makes_no_trip(w):  # noqa: F811
    to_requested(w)
    assert answer(w, "V1", supply=w.supply(cost="MAP-3"))["error"] == "RECHECK_FAILED"
    assert w.sql("select reason from dispatch_events where kind = 'CLOSED'") == [("COST_CHANGED",)] * 2
    assert_no_trip(w)


@pytest.mark.parametrize("cost", ["", {}, False], ids=str)
def test_unreadable_cost_version_keeps_the_request(w, cost):  # noqa: F811
    to_requested(w)
    before = w.events()
    with pytest.raises(EvidenceStale):
        answer(w, "V1", supply=w.supply(cost=cost))
    assert attempts(w) == [(1, "D-V1", None, None)] and state(w) == ("DRIVER_PENDING", None) and w.events() == before
    assert answer(w, "V1")["outcome"] == "APPLIED"


def test_missing_evidence_changes_nothing_and_can_be_retried(w):  # noqa: F811
    """도착 시각을 잠시 알 수 없을 뿐이다. 요청을 그대로 두고 같은 키로 다시 받는다."""
    to_requested(w)
    key, before = uuid.uuid4(), w.events()
    with pytest.raises(EvidenceStale):
        answer(w, "V1", key=key, supply=w.supply(cost=None))
    w.sql("update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null, seq = seq + 1 where shift_id = 'S-V1'")
    with pytest.raises(EvidenceStale):
        answer(w, "V1", key=key)
    assert attempts(w) == [(1, "D-V1", None, None)] and w.count("trips") == 0 and w.events() == before
    assert w.count("idempotency_keys", "key = %s", key) == 0
    assert answer(w, "V1", key=key, supply=w.supply({("V1", "B"): "13:09:00"}))["outcome"] == "APPLIED"


def test_accept_waits_until_the_hand_over_is_complete(w):  # noqa: F811
    to_requested(w)
    w.sql(UNSENT)
    key = uuid.uuid4()
    with pytest.raises(repo.DispatchLost):
        answer(w, "V1", key=key)
    assert w.count("trips") == 0 and attempts(w) == [(1, "D-V1", None, None)]
    assert consume(w) == w.pid() and answer(w, "V1", key=key)["outcome"] == "APPLIED"


def test_missing_first_request_never_becomes_a_trip(w):  # noqa: F811
    to_requested(w)
    w.sql("update driver_requests set attempt_no = 2")
    assert answer(w, "V1", 2)["error"] == "RECHECK_FAILED" and state(w) == ("CLOSED", "RECHECK_FAILED")
    assert_no_trip(w)


def test_crash_while_saving_keeps_the_request(w, monkeypatch):  # noqa: F811
    to_requested(w)
    key, before = uuid.uuid4(), w.events()
    emit = repo.emit

    async def crash(conn, type, *args):
        if type == "dispatch.assigned":
            raise RuntimeError
        await emit(conn, type, *args)
    with monkeypatch.context() as patch:
        patch.setattr(repo, "emit", crash)
        with pytest.raises(RuntimeError):
            answer(w, "V1", key=key)
    assert attempts(w) == [(1, "D-V1", None, None)] and w.count("trips") == 0 and w.events() == before
    assert answer(w, "V1", key=key)["outcome"] == "APPLIED"


@pytest.mark.parametrize("before, after", [(16000, 15000), (15000, 15000), (14999, None)], ids=["인하", "유지", "인상"])
def test_agreed_cap_never_rises_when_dispatched_again(w, before, after):  # noqa: F811
    """이번에 제시한 상한은 15,000원이다. 앞서 동의한 상한보다 높으면 확정하지 않는다."""
    to_requested(w)
    w.sql("update calls set agreed_cap = %s where call_id = 'C-1042'", before)
    done = answer(w, "V1")
    assert (done["outcome"], done["error"]) == (("APPLIED", None) if after else ("REJECTED", "RECHECK_FAILED"))
    assert w.one("select agreed_cap from calls where call_id = 'C-1042'") == (after or before)
    assert w.count("trips") == int(after is not None)


@pytest.mark.parametrize("agreed", [None, 30000])
def test_one_person_call_is_confirmed_without_an_agreed_cap(w, agreed):  # noqa: F811
    """처음부터 C-1043의 P3 혼자 한 곳에서 내린다. 같은 수락을 다시 보내도 그대로다."""
    w.sql("update calls set mode = 'SOLO', agreed_cap = %s where call_id = 'C-1043'", agreed)
    whole, fare = copy.deepcopy(w.j["result"]["candidates"][0]), w.quote()["parties"][1]
    last, time = whole["route_plan"]["stops"][2], whole["route_plan"]["passenger_times"][2]
    plan = {**whole["route_plan"], "stops": [{**last, "sequence": 1, "eta": "2026-12-24T13:43:00Z"}],
            "passenger_times": [{**time, "pooled_seconds": time["solo_seconds"], "detour_seconds": 0}],
            "legs": [{"from": "POINT-01", "to": "STOP-3", "distance_m": 7400, "duration_seconds": 1680, "on_board": ["P3"]}]}
    alone = {**whole, "candidate_id": "S1", "calls": whole["calls"][1:], "seat_count": 1, "route_plan": plan}
    fare |= {"pooled_estimate_krw": 18000, "saving_krw": 0, "offered_cap_krw": 19000, "shares": [{"participant_id": "P3", "estimate_krw": 18000}]}
    quote = w.quote(candidate_id="S1", parties=[fare], leg_fares_krw=[18000], estimated_income_krw=18000)
    w.j["request"] |= {"job_id": "J40", "calls": w.j["request"]["calls"][1:], "party_snapshots": w.j["request"]["party_snapshots"][1:]}
    register(w)
    assert ask_quote(w, quote, alone)["outcome"] == "APPLIED"
    assert run(w, lambda c: service.hold_alone(c, "J40", alone, "B-3", quote, w.supply()))["outcome"] == "APPLIED"
    pid = w.one("select proposal_id from proposals")
    assert run(w, lambda c: service.open_attempt(c, pid, 1, 0, w.supply()))["outcome"] == "APPLIED"
    body, key = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}, uuid.uuid4()
    first, again = [run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, key, "hash", w.supply())) for _ in range(2)]
    assert first["outcome"] == "APPLIED" and again["data"] == first["data"]
    assert w.statuses() == {"C-1042": "REQUESTED", "C-1043": "CONFIRMED"}
    assert w.sql("select participant_id from trip_passengers") == [("P3",)]
    assert w.sql("select sequence, kind from trip_stops order by sequence") == [(1, "PICKUP"), (2, "DROPOFF")]
    assert w.one("select cap from offer_parties") == 19000 and w.one("select agreed_cap from calls where call_id = 'C-1043'") == agreed


@pytest.mark.parametrize("agreed", [None, 30000])
def test_party_only_is_confirmed_without_a_hand_over(w, agreed):  # noqa: F811
    hold_alone(w)
    w.sql("update calls set agreed_cap = %s where call_id = 'C-1042'", agreed)
    pid = w.one("select proposal_id from proposals")
    assert run(w, lambda c: service.open_attempt(c, pid, 1, 0, w.supply()))["outcome"] == "APPLIED"
    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    assert run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, uuid.uuid4(), "hash", w.supply()))["outcome"] == "APPLIED"
    assert (w.count("trips"), w.count("trip_parties"), w.count("trip_passengers"), w.count("trip_stops")) == (1, 1, 2, 3)
    assert w.statuses() == {"C-1042": "CONFIRMED", "C-1043": "REQUESTED"} and len(w.events("dispatch.assigned")) == 2
    # 견적의 상한(24,000원)은 동의받은 값이 아니다. 정산이 이 값으로 요금을 깎지 않게 남기지 않는다
    assert w.one("select cap from offer_parties") == 24000 and w.one("select agreed_cap from calls where call_id = 'C-1042'") == agreed


def test_confirmed_group_does_not_touch_another(w):  # noqa: F811
    cars(w, "V2", seen="13:04:00")
    other = w.another("-two", bay="B-4")
    for one in (w, other):
        to_proposed(one)
    for one in (w, other):
        reply(one, "P2")
        reply(one, "P3")
    assert {consume(w), consume(w)} == {w.pid(), other.pid()}
    shift, = w.sql("select shift_id from driver_requests where proposal_id = %s", w.pid())[0]
    assert answer(w, shift.removeprefix("S-"))["outcome"] == "APPLIED"
    assert state(other) == ("DRIVER_PENDING", None) and w.count("dispatch_member_holds", "proposal_id = %s", other.pid()) == 3
    assert w.sql("select status from reservations where proposal_id = %s", other.pid()) == [("HELD",)]
