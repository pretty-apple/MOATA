"""#277 1인 단독의 견적과 승차 칸 확보. 단위 테스트는 조회를 대신하고, DB 사례는 Postgres가 있는 CI에서 돈다."""
import asyncio
import os
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from test_dispatch_solo_candidate import NOW, Conn, ready, request_for, t
from test_dispatch_solo_inputs import CALL, Sources, add_solo, area
from test_dispatch_solo_registration import prepare, register
from test_dispatch_store import counts, dsn, run, w  # noqa: F401
from test_dispatch_quoting import party_only

from dispatch import quoting, service
from dispatch import repository as repo
from dispatch.solo_candidate import InvalidInput, builder

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture
def locked(monkeypatch):
    """잠금 안의 조회를 대신한다. 견적을 받는 동안 흐른 시각은 state["now"]로 바꾼다."""
    state = {"now": NOW, "saved": None, "error": None, "quoted": 0, "outcome": "APPLIED", "party": {}, "call": {}, "asked": []}

    async def row(conn, query, *args):
        if "dispatch_context" in query:
            return state["saved"]
        if "from calls where call_id = %s and scheduled_at" in query:
            return None
        if "dispatch_generation from calls" in query:
            return {"dispatch_job_id": "J-S1", "dispatch_generation": 1}
        body = request_for(ready())
        party = body["party_snapshots"][0]
        party |= state["party"]
        if "call_conditions" in query:
            current = {"status": "REQUESTED", "payment_type": "CARD", "has_via": False,
                       **{k: party[k] for k in ("mode", "taxi_type", "headcount")}}
            return current | state["call"]
        return {"request_body": body}

    async def clock(conn):
        return state["now"]

    async def nothing(*args, **kw):
        return None

    async def empty(*args, **kw):
        return {}

    async def check_calls(*args):
        return state["error"]

    async def quote_for(conn, job_id, candidate_id, make_quote, alone=None):
        state["quoted"] += 1
        state["now"] = state.get("after_quote", state["now"])
        if state["outcome"] != "APPLIED":
            return service.rejected(state["outcome"])
        return service.result("APPLIED", {"quote": {"quote_id": "Q1"}})

    async def past_recheck(*args):
        raise Passed

    for name, fake in (("row", row), ("clock", clock), ("lock", nothing), ("lock_drivers", nothing), ("load_calls", empty),
                       ("load_place", nothing)):
        monkeypatch.setattr(repo, name, fake)
    monkeypatch.setattr(service, "_check_calls", check_calls)
    monkeypatch.setattr(service.expiry, "has_ours_due", past_recheck)
    monkeypatch.setattr(quoting, "quote_for", quote_for)
    return state


class Passed(Exception):
    """재검사를 지나 확보의 다음 단계에 닿았다."""


def hold(build=None, supply=None, make_quote=None):
    async def unasked(conn, basis):
        return None
    return asyncio.run(quoting.hold_single(Conn(), "J-S1", build or builder(ready()), make_quote or unasked, supply or {}))


@pytest.mark.parametrize("taxi", ["MEDIUM", "DELUXE"])
def test_the_quote_basis_carries_the_vehicle_of_the_call(monkeypatch, taxi):
    monkeypatch.setattr(service.rules, "fare_parties", lambda calls: [])
    job = {"job_id": "J-S1", "request_body": {"route_cost_version": "MAP-2"}}
    assert service._quote_basis(job, {}, {CALL: {"limits": {"taxi_type": taxi}}})["taxi_type"] == taxi


@pytest.mark.parametrize("party, call, reason", [
    ({"mode": "PARTY_ONLY"}, {}, "UNSUPPORTED_VEHICLE"),
    ({"taxi_type": "LARGE"}, {"taxi_type": "LARGE"}, "UNSUPPORTED_VEHICLE"),
    ({"headcount": 5}, {"headcount": 5}, "UNSUPPORTED_VEHICLE"),
    ({}, {"payment_type": "CASH"}, "UNSUPPORTED_CALL"),
    ({}, {"has_via": True}, "UNSUPPORTED_CALL"),
    ({}, {"taxi_type": "MEDIUM"}, "CALL_CHANGED"),
    ({}, {"headcount": 2}, "CALL_CHANGED"),
    ({}, {"status": "CANCELED"}, "CALL_CHANGED"),
], ids=["일행 전용", "대형", "5인", "현금", "경유", "차종 변경", "인원 변경", "취소"])
def test_a_deluxe_call_outside_the_scope_is_not_quoted(locked, party, call, reason):
    locked["party"], locked["call"] = {"taxi_type": "DELUXE"} | party, call
    assert hold()["error"] == reason and locked["quoted"] == 0


@pytest.mark.parametrize("taxi, call", [
    ("MEDIUM", {"taxi_type": "DELUXE"}),
    ("MEDIUM", {"mode": "PARTY_ONLY"}),
    ("DELUXE", {"mode": "PARTY_ONLY"}),
    ("MEDIUM", {"headcount": 2}),
], ids=["중형이 모범으로", "중형이 일행으로", "모범이 일행으로", "중형 인원 변경"])
def test_a_solo_call_that_differs_from_its_job_asks_no_fare(locked, taxi, call):
    locked["party"], locked["call"] = {"taxi_type": taxi}, call
    built = []

    async def build(conn, job_id):
        built.append(job_id)

    async def make_quote(conn, basis):
        locked["asked"].append(basis)
    assert hold(build, make_quote=make_quote)["error"] == "CALL_CHANGED"
    assert (built, locked["asked"], locked["quoted"]) == ([], [], 0)


@pytest.mark.parametrize("call", [{"payment_type": "CASH"}, {"has_via": True}], ids=["현금", "경유"])
def test_medium_keeps_cash_and_via(locked, call):
    locked["call"] = call
    with pytest.raises(Passed):
        hold()


def test_a_deluxe_call_without_its_row_is_not_quoted(locked, monkeypatch):
    known = repo.row

    async def row(conn, query, *args):
        return None if "call_conditions" in query else await known(conn, query, *args)
    monkeypatch.setattr(repo, "row", row)
    locked["party"] = {"taxi_type": "DELUXE"}
    assert hold()["error"] == "CALL_CHANGED" and locked["quoted"] == 0


def test_a_basis_that_still_holds_goes_on_to_the_hold(locked):
    with pytest.raises(Passed):
        hold()


@pytest.mark.parametrize("clock, reason", [("13:05:00", "EXPIRED"), ("13:10:00", "EXPIRED")], ids=["작업 마감 정각", "작업 마감 뒤"])
def test_limit_reached_while_quoting_holds_nothing(locked, clock, reason):
    locked["after_quote"] = datetime.fromisoformat(t(clock))
    with pytest.raises(InvalidInput) as e:
        hold()
    assert e.value.reason == reason and locked["quoted"] == 1


def test_cost_expiry_alone_is_seen_inside_the_lock(locked):
    locked["after_quote"] = NOW + timedelta(seconds=30)
    with pytest.raises(InvalidInput) as e:
        hold(builder(ready(valid_until=t("13:04:32"), legs=[{**ready()["route_legs"][0], "valid_until": t("13:04:32")}])))
    assert e.value.reason == "COST_STALE"


def test_candidate_gone_while_quoting_holds_nothing(locked):
    still_there = iter([True, False])

    async def build(conn, job_id):
        return await builder(ready())(conn, job_id) if next(still_there) else None
    assert hold(build)["error"] == "NO_CANDIDATE"


def test_lost_ownership_is_reported_before_the_basis_is_read_again(locked):
    calls = []

    async def build(conn, job_id):
        calls.append(job_id)
        return await builder(ready())(conn, job_id)
    locked["error"] = "STALE_JOB"
    assert hold(build)["error"] == "STALE_JOB" and calls == ["J-S1"]


def test_refused_quote_is_returned_without_a_hold(locked):
    locked["outcome"] = "REQUOTE"
    assert hold()["error"] == "REQUOTE"


def test_the_callers_supply_is_not_changed(locked):
    supply = {"route_cost_version": "MAP-2"}
    with pytest.raises(Passed):
        hold(supply=supply)
    assert supply == {"route_cost_version": "MAP-2"}


@pytest.mark.parametrize("status, seconds, outcome", [
    ("DRIVER_PENDING", 1, "REPLAY"), ("CONFIRMED", -60, "REPLAY"), ("DRIVER_PENDING", 0, "REJECTED"), ("CLOSED", 60, "REJECTED"),
], ids=["살아 있음", "확정", "만료 정각", "닫힘"])
def test_only_a_live_hold_is_replayed(locked, status, seconds, outcome):
    locked["saved"] = {"proposal_id": "prop_1", "status": status, "expires_at": NOW + timedelta(seconds=seconds)}
    done = hold()
    assert done["outcome"] == outcome and locked["quoted"] == 0
    assert done["error"] == ("HOLD_LOST" if outcome == "REJECTED" else None)


@needs_db
def test_closed_hold_is_not_replayed(w):  # noqa: F811
    build, make_quote = party_only(w)

    def once():
        return run(w, lambda c: quoting.hold_single(c, "J40", build, make_quote, w.supply()))
    first = once()
    assert first["outcome"] == "APPLIED", first
    w.sql("update proposals set status = 'CLOSED', close_reason = 'CALL_CANCELED' where proposal_id = %s", first["data"]["proposal_id"])
    assert once()["error"] == "HOLD_LOST"
    assert w.count("proposals") == 1 == w.count("dispatch_quotes")


@needs_db
def test_basis_lost_while_quoting_leaves_no_hold(w):  # noqa: F811
    build, make_quote = party_only(w)
    still_there = iter([True, False])

    async def fading(conn, job_id):
        return await build(conn, job_id) if next(still_there) else None
    done = run(w, lambda c: quoting.hold_single(c, "J40", fading, make_quote, w.supply()))
    assert done["error"] == "NO_CANDIDATE" and counts(w) == (0,) * 6


def test_the_save_is_bounded_by_job_deadline_and_cost_expiry():
    job, until = {"request_body": {"deadline": t("13:05:00")}}, NOW + timedelta(minutes=5)
    deadline, cost = datetime.fromisoformat(t("13:05:00")), NOW + timedelta(seconds=10)
    assert service._apply_by(job, until, {"recheck": None}) == until  # 단독 재검사가 없는 동승 확보는 그대로
    assert service._apply_by(job, until, {"recheck": object()}) == deadline
    assert service._apply_by(job, until, {"recheck": object(), "cost_until": cost}) == cost


def test_a_limit_passed_during_the_save_rolls_it_back(monkeypatch):
    sent = []

    async def change(conn, query, *values):
        sent.append(values)
        return 0

    async def clock(conn):
        return NOW

    class Writes:
        async def execute(self, query, values=None):
            return None
    monkeypatch.setattr(repo, "change", change)
    monkeypatch.setattr(repo, "clock", clock)
    p = {"proposal_id": "P-1", "reservation": {"expires_at": NOW + timedelta(minutes=5)}, "apply_by": NOW, "job_id": "J-S1",
         "candidate_id": "S", "zone_id": "B", "rep_by": None, "secure_by": NOW, "quote_id": "Q", "quote_until": NOW, "snapshot": {"seat_count": 1},
         "calls": {"C-S1": {"people": []}}, "bay_id": "B-3", "pickup_at": NOW, "end_at": NOW, "leave_by": NOW + timedelta(minutes=1)}
    with pytest.raises(service.Late, match="HOLD_EXPIRED"):
        asyncio.run(service._save_hold(Writes(), p, {}, NOW))
    assert NOW in sent[0]


@pytest.mark.parametrize("status, seconds", [("CLOSED", 60), ("DRIVER_PENDING", 0)], ids=["닫힘", "만료 정각"])
def test_a_dead_hold_found_inside_the_lock_is_not_replayed(locked, monkeypatch, status, seconds):
    async def quote_for(*args, **kw):
        locked["saved"] = {"proposal_id": "P-1"}  # 처음 확인한 뒤에 다른 실행이 남겼다
        return service.result("APPLIED", {"quote": {"quote_id": "Q1"}})

    async def load_proposal(conn, proposal_id):
        return {"status": status, "expires_at": NOW + timedelta(seconds=seconds)}
    monkeypatch.setattr(quoting, "quote_for", quote_for)
    monkeypatch.setattr(repo, "load_proposal", load_proposal)
    assert hold()["error"] == "HOLD_LOST"


def chosen_again(locked, change):
    """두 번째 선택만 change로 바꿔 돌려준다."""
    seen = []

    async def build(conn, job_id):
        candidate, bay_id = await builder(ready())(conn, job_id)
        seen.append(job_id)
        return change(candidate, bay_id) if len(seen) == 2 else (candidate, bay_id)
    return build


@pytest.mark.parametrize("change", [
    lambda c, bay: (c, "B-4"), lambda c, bay: (c | {"pickup_point_id": "POINT-02"}, bay),
    lambda c, bay: (c | {"route_plan": c["route_plan"] | {"legs": [c["route_plan"]["legs"][0] | {"duration_seconds": 901}]}}, bay),
], ids=["칸", "지점", "구간 비용"])
def test_a_different_choice_is_quoted_again(locked, change):
    assert hold(chosen_again(locked, change))["error"] == "REQUOTE"


def test_a_later_pickup_time_alone_keeps_the_quote(locked):
    def later(candidate, bay_id):
        plan = candidate["route_plan"] | {"pickup_at": t("13:04:30")}
        return candidate | {"route_plan": plan, "candidate_id": "S-later"}, bay_id
    with pytest.raises(Passed):
        hold(chosen_again(locked, later))


@needs_db
def test_cost_expiry_at_the_save_holds_nothing(w):  # noqa: F811
    build, make_quote = party_only(w)
    done = run(w, lambda c: quoting.hold_single(c, "J40", build, make_quote, w.supply(), cost_until=w.at("13:04:02")))
    assert done["error"] == "HOLD_EXPIRED" and counts(w) == (0,) * 6


def registered_solo(w, taxi="MEDIUM"):
    """P07이 저장한 즉시 단독 한 건을 #275로 등록한다. (#274에 넘길 입력, make_quote)."""
    add_solo(w, taxi=taxi)
    w.sql("update calls set payment_type = 'CARD' where call_id = %s", CALL)
    sources = Sources(w, walk=120)
    sources.walk_change = lambda rows: [r if r["pickup_point_id"] == "POINT-01" else r | {"status": "NO_ROUTE", "walk_seconds": None}
                                        for r in rows]  # 기사가 기다리는 B구역만 남긴다
    got = prepare(w, sources=sources)
    assert got["outcome"] == "READY" and register(w, got) == ("APPLIED", None)

    async def make_quote(conn, basis):
        candidate = basis["candidate"]
        (call_id, party), = basis["parties"].items()
        fare = {"call_id": call_id, "policy_id": party["policy_id"], "solo_estimate_krw": 24000, "pooled_estimate_krw": 24000,
                "saving_krw": 0, "offered_cap_krw": 24000,
                "shares": [{"participant_id": party["participants"][0], "estimate_krw": 24000}]}
        return {**{k: candidate[k] for k in ("candidate_id", "route_plan_id", "route_plan_version")}, "quote_id": "Q-S1",
                "valid_until": w.z("13:10:00"), "parties": [fare], "leg_fares_krw": [24000], "estimated_income_krw": 24000}
    return got["found"], make_quote


def hold_registered(w, found, make_quote):
    cost_until = datetime.fromisoformat(found["valid_until"])
    return run(w, lambda c: quoting.hold_single(c, "J-S1", builder(found), make_quote, w.supply(), cost_until=cost_until))


@needs_db
def test_a_registered_solo_call_is_held_once_and_replayed(w):  # noqa: F811
    found, make_quote = registered_solo(w)
    first = hold_registered(w, found, make_quote)
    assert (first["outcome"], first["error"]) == ("APPLIED", None)
    assert first["data"]["proposal_status"] == "DRIVER_PENDING"
    assert w.sql("select status, active_proposal_id is not null from calls where call_id = %s", CALL) == [("PROVISIONAL", True)]
    again = hold_registered(w, found, make_quote)
    assert (again["outcome"], again["data"]["proposal_id"]) == ("REPLAY", first["data"]["proposal_id"])
    assert (w.count("proposals"), w.count("reservations"), w.count("dispatch_quotes")) == (1, 1, 1)


@needs_db
def test_a_call_changed_after_registration_is_not_held(w):  # noqa: F811
    found, make_quote = registered_solo(w)
    w.sql("update calls set version = version + 1 where call_id = %s", CALL)
    done = hold_registered(w, found, make_quote)  # 선택기는 세대만 읽어 버전 변경은 견적 요청이 거절한다
    assert (done["outcome"], done["error"]) == ("REJECTED", "CALL_CHANGED")
    assert (w.count("proposals"), w.count("reservations"), w.count("dispatch_quotes")) == (0, 0, 0)


@needs_db
@pytest.mark.parametrize("taxi, car, error", [
    ("DELUXE", "DELUXE", None), ("DELUXE", "MEDIUM", "RESELECT_RESOURCE"), ("MEDIUM", "DELUXE", "RESELECT_RESOURCE"),
], ids=["모범에 모범", "모범에 중형", "중형에 모범"])
def test_a_solo_call_is_held_only_when_a_car_of_its_type_is_there(w, taxi, car, error):  # noqa: F811
    for table in ("vehicles", "registrations"):
        w.sql(f"update {table} set taxi_type = %s", car)
    found, make_quote = registered_solo(w, taxi)
    done = hold_registered(w, found, make_quote)
    assert (done["outcome"], done["error"]) == ("REJECTED" if error else "APPLIED", error)
    held = 0 if error else 1
    assert (w.count("proposals"), w.count("reservations"), w.count("dispatch_member_holds")) == (held,) * 3
    assert w.one("select basis->>'taxi_type' from dispatch_quotes") == taxi


def cars(w, **kinds):
    """B구역에서 기다리는 차. V1은 이미 있다."""
    for vehicle, taxi in kinds.items():
        if vehicle != "V1":
            w.driver(vehicle, zone="B", phase="WAITING", arrived="13:00:00")
        w.sql("update vehicles set taxi_type = %s where vehicle_id = %s", taxi, vehicle)
        w.sql("update registrations set taxi_type = %s where vehicle_id = %s", taxi, vehicle)


@needs_db
def test_a_deluxe_call_is_asked_and_confirmed_only_with_a_deluxe_car(w):  # noqa: F811
    cars(w, V1="MEDIUM", V2="DELUXE")
    pid = hold_registered(w, *registered_solo(w, "DELUXE"))["data"]["proposal_id"]
    asked = run(w, lambda c: service.open_attempt(c, pid, 1, 0, w.supply()))
    assert (asked["outcome"], asked["error"]) == ("APPLIED", None)
    assert w.sql("select vehicle_id from driver_requests") == [("V2",)]
    reply = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    done = run(w, lambda c: service.reply_driver(c, "D-V2", pid, reply, uuid4(), "h", w.supply()))
    assert done["data"]["proposal_status"] == "CONFIRMED" and w.sql("select shift_id from trips") == [("S-V2",)]


@needs_db
def test_a_deluxe_hold_without_a_deluxe_car_left_asks_nobody(w):  # noqa: F811
    cars(w, V1="MEDIUM", V2="DELUXE")
    pid = hold_registered(w, *registered_solo(w, "DELUXE"))["data"]["proposal_id"]
    w.sql("update shifts set duty_status = 'OFFLINE', offline_at = %s where shift_id = 'S-V2'", w.at("13:04:02"))
    done = run(w, lambda c: service.open_attempt(c, pid, 1, 0, w.supply()))
    assert done["outcome"] == "REJECTED" and w.count("driver_requests") == 0
    assert w.sql("select status, close_reason from proposals") == [("CLOSED", "NO_DRIVER")]
    assert w.count("reservations", "status = 'HELD'") == w.count("dispatch_member_holds") == 0


@needs_db
def test_a_waypoint_added_after_registration_holds_nothing(w):  # noqa: F811
    found, make_quote = registered_solo(w)
    w.sql("update calls set via = origin where call_id = %s", CALL)
    with pytest.raises(InvalidInput) as e:
        hold_registered(w, found, make_quote)
    assert e.value.reason == "ROUTE_CHANGED" and w.count("proposals") == 0
