import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_dispatch_cancel import everything, leave, returned, to_confirmed
from test_dispatch_proposal import counts, prepare, propose
from test_dispatch_requests import answer, book_benefits, to_requested
from test_dispatch_store import dsn, race, run, w  # noqa: F401

from accounts import sessions
from core import auth, http
from core.http import ApiError
from dispatch import cancel, driver_trip, recovery_api, rematch, search
from dispatch.matching_port import DispatchPort
from trips import service as trips_service
from trips.schemas import ArrivalIn
from matching import proposals
from dispatch.rematch import RematchRefused, apply_rematch, precheck, read_state, recheck


def t(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


NOW = t("14:05:00")
STATE = {"is_representative": True, "is_trip_active": True, "has_boarded": False, "arrived_at": None, "departed_at": None,
         "canceled_at": t("14:04:00"), "call_version": 3, "trip_version": 7, "headcount": 2, "confirmed_headcount": 2, "cap_krw": 15000,
         "wait_limits": {"call_a": t("14:15:00")}}
CHOICE = {"decision": "REMATCH_WITH_CAP", "call_version": 3, "trip_version": 7, "confirmed_headcount": 2, "confirmed_cap_krw": 15000}


def ask(state=None, choice=None, now=NOW):
    return precheck(STATE | (state or {}), CHOICE | (choice or {}), now)


def test_all_prerequisites_keep_the_agreed_cap_and_headcount():
    assert ask() == (None, {"call_version": 3, "trip_version": 7, "headcount": 2, "cap_krw": 15000, "canceled_at": t("14:04:00"),
                            "until": t("14:09:00"), "wait_limits": {"call_a": t("14:15:00")}})


def refused(result, reason):
    assert result == (reason, None)


@pytest.mark.parametrize("state, choice, reason", [
    ({"is_representative": False}, {}, "NOT_CALL_REPRESENTATIVE"),
    ({}, {"decision": "DEPART_WITH_REMAINING"}, "NOT_CHOSEN"),
    ({}, {"decision": None}, "NOT_CHOSEN"),
    ({}, {"call_version": 2}, "STATE_VERSION_CONFLICT"),
    ({}, {"trip_version": 8}, "STATE_VERSION_CONFLICT"),
    ({"is_trip_active": False}, {}, "TRIP_NOT_ELIGIBLE"),
    ({"has_boarded": True}, {}, "TRIP_NOT_ELIGIBLE"),
    ({"arrived_at": NOW}, {}, "TRIP_NOT_ELIGIBLE"),
    ({"departed_at": NOW}, {}, "TRIP_NOT_ELIGIBLE"),
    ({"canceled_at": None}, {}, "TRIP_NOT_ELIGIBLE"),
    ({"canceled_at": t("14:05:01")}, {}, "TRIP_NOT_ELIGIBLE"),
    ({"headcount": 1}, {}, "HEADCOUNT_CHANGED"),
    ({}, {"confirmed_headcount": 1}, "HEADCOUNT_CHANGED"),
    ({"cap_krw": None}, {"confirmed_cap_krw": None}, "CAP_MISSING"),
    ({}, {"confirmed_cap_krw": 15001}, "CAP_CHANGED"),
    ({}, {"confirmed_cap_krw": 14999}, "CAP_CHANGED"),
], ids=["대표 아님", "남은 인원 출발 선택", "선택 없음", "지난 호출 버전", "다른 운행 버전", "끝난 운행", "탑승", "기사 도착", "출발", "취소 없음",
        "미래의 취소", "인원 감소", "다른 인원 확인", "상한 없음", "상한 인상", "상한 인하"])
def test_each_unmet_prerequisite_is_named(state, choice, reason):
    refused(ask(state, choice), reason)


def test_someone_who_is_not_the_representative_learns_nothing_else():
    refused(ask({"is_representative": False, "has_boarded": True, "cap_krw": None}), "NOT_CALL_REPRESENTATIVE")


@pytest.mark.parametrize("state, choice", [
    ({"is_representative": 1}, {}), ({"is_trip_active": None}, {}), ({"has_boarded": 0}, {}), ({"cap_krw": True}, {"confirmed_cap_krw": True}),
    ({"cap_krw": -1}, {"confirmed_cap_krw": -1}), ({"headcount": True, "confirmed_headcount": True}, {"confirmed_headcount": True}),
    ({"call_version": None}, {"call_version": None}), ({"canceled_at": "14:04:00"}, {}),
], ids=["대표 1", "운행 모름", "탑승 0", "참은 상한", "음수 상한", "참은 인원", "버전 없음", "문자 시각"])
def test_values_of_the_wrong_kind_are_not_a_basis(state, choice):
    refused(ask(state, choice), "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("key", list(STATE))
def test_a_missing_fact_is_not_a_basis(key):
    refused(precheck({k: v for k, v in STATE.items() if k != key}, CHOICE, NOW), "BASIS_INSUFFICIENT")


def test_time_without_a_zone_is_not_a_basis():
    refused(ask(now=NOW.replace(tzinfo=None)), "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("headcount", [0, -1])
def test_the_headcount_is_a_positive_number(headcount):
    refused(ask({"headcount": headcount, "confirmed_headcount": headcount}, {"confirmed_headcount": headcount}), "BASIS_INSUFFICIENT")


def test_a_zero_version_or_cap_is_still_a_value():
    same = {"call_version": 0, "trip_version": 0, "cap_krw": 0}
    assert ask(same, {"call_version": 0, "trip_version": 0, "confirmed_cap_krw": 0}).reason is None


@pytest.mark.parametrize("limits, until", [(["14:15:00"], "14:09:00"), (["14:07:00", "14:15:00"], "14:07:00")],
                         ids=["취소 확정 5분", "더 이른 최초 마감"])
def test_the_window_ends_at_the_earlier_of_five_minutes_and_the_first_deadline(limits, until):
    state = {"wait_limits": {f"call_{i}": t(x) for i, x in enumerate(limits)}}
    end = t(until)
    assert ask(state, now=end.replace(microsecond=0) - timedelta(microseconds=1)).basis["until"] == end
    refused(ask(state, now=end), "WINDOW_CLOSED")


@pytest.mark.parametrize("limits", [None, {}, [], [t("14:15:00")], {"call_a": None}, {"call_a": "14:15:00"},
                                    {"call_a": t("14:15:00").replace(tzinfo=None)}])
def test_without_every_first_deadline_there_is_no_window(limits):
    refused(ask({"wait_limits": limits}), "BASIS_INSUFFICIENT")


def again(over=None, now=NOW, basis=None):
    return recheck(basis or ask().basis, STATE | (over or {}), now)


def test_the_same_conditions_still_hold_just_before_joining():
    assert again() is None
    assert again(now=t("14:08:59")) is None


@pytest.mark.parametrize("over, reason", [
    ({"arrived_at": NOW}, "TRIP_NOT_ELIGIBLE"),
    ({"has_boarded": True}, "TRIP_NOT_ELIGIBLE"),
    ({"departed_at": NOW}, "TRIP_NOT_ELIGIBLE"),
    ({"is_trip_active": False}, "TRIP_NOT_ELIGIBLE"),
    ({"is_representative": False}, "NOT_CALL_REPRESENTATIVE"),
    ({"canceled_at": t("14:04:30")}, "BASIS_CHANGED"),
    ({"trip_version": 8}, "BASIS_CHANGED"),
    ({"call_version": 4}, "BASIS_CHANGED"),
    ({"headcount": 1, "confirmed_headcount": 1}, "BASIS_CHANGED"),
    ({"cap_krw": 16000}, "BASIS_CHANGED"),
    ({"wait_limits": {"call_a": t("14:08:00")}}, "BASIS_CHANGED"),
    ({"wait_limits": None}, "BASIS_INSUFFICIENT"),
], ids=["도착", "탑승", "출발", "운행 종료", "대표 아님", "취소 시각이 다시 잡힘", "운행 버전", "호출 버전", "인원", "상한", "마감 당겨짐", "마감 모름"])
def test_joining_is_refused_when_anything_moved(over, reason):
    assert again(over) == reason


def test_time_alone_closes_the_window_just_before_joining():
    assert again(now=t("14:09:00")) == "WINDOW_CLOSED"


PAIR = {"call_a": t("14:07:00"), "call_b": t("14:15:00")}


@pytest.mark.parametrize("limits", [
    {"call_a": t("14:07:00")},
    {"call_a": t("14:07:00"), "call_b": t("14:16:00")},
    {"call_a": t("14:07:00"), "call_c": t("14:15:00")},
    {"call_a": t("14:15:00"), "call_b": t("14:07:00")},
    PAIR | {"call_c": t("14:20:00")},
], ids=["하나 빠짐", "늦은 쪽 변경", "다른 호출", "서로 바뀜", "하나 늘어남"])
def test_every_first_deadline_of_each_call_must_be_unchanged(limits):
    basis = ask({"wait_limits": PAIR}).basis
    assert again({"wait_limits": limits}, basis=basis) == "BASIS_CHANGED"
    assert again({"wait_limits": dict(reversed(PAIR.items()))}, basis=basis) is None


def test_the_basis_keeps_its_own_copy_of_the_deadlines():
    limits = dict(PAIR)
    basis = ask({"wait_limits": limits}).basis
    limits["call_b"] = t("14:16:00")
    assert basis["wait_limits"] == PAIR


class Store:
    """apply_rematch가 읽는 저장 값만 흉내 낸다. SQL이 실제 스키마에서 도는지는 확인하지 않는다. 쓰기는 모두 실패한다."""

    def __init__(self, monkeypatch, **over):
        self.data = {"member": True, "status": "CONFIRMED", "state_version": 3, "condition_version": 5, "trip_version": 7, "trip_id": "trip_1",
                     "trip_status": "ASSIGNED", "started_at": None, "canceled_at": t("14:04:00"), "arrived_at": None, "boarded": None,
                     "riding": 2, "consented": 2, "cap": 15000, "wait_limit": t("14:15:00"), "rep": "ptc_1", "decided": None,
                     "now": NOW, "others": {}} | over
        self.locks = []
        for name in ("lock", "lock_drivers", "clock", "row", "rows"):
            monkeypatch.setattr(rematch.repo, name, getattr(self, name))
        monkeypatch.setattr(rematch, "lock_trip", self.lock_trip)

    async def lock(self, conn):
        self.locks.append("dispatch")

    async def lock_trip(self, conn, call_id):
        self.locks.append("trip")
        d = self.data
        if d["trip_id"] is None:
            return None, {}
        trip = {"trip_id": d["trip_id"], "status": d["trip_status"], "version": d["trip_version"], "started_at": d["started_at"],
                "shift_id": "shift_1"}
        return trip, {"call_a": d["rep"]} | d["others"]

    async def lock_drivers(self, conn, shift_ids):
        assert shift_ids == ["shift_1"]
        self.locks.append("driver")

    async def clock(self, conn):
        assert self.locks == ["dispatch", "trip", "driver"]  # 시각도 다 잠근 뒤에 읽는다
        return self.data["now"]

    async def row(self, conn, query, *args):
        d = self.data
        if "from trips t join trip_parties" in query:
            return d["trip_id"] and {"trip_id": d["trip_id"], "status": d["trip_status"], "version": d["trip_version"],
                                     "started_at": d["started_at"], "shift_id": "shift_1"}
        if "join party_members" in query:
            return d["member"] and {"status": d["status"], "state_version": d["state_version"], "version": d["condition_version"], "agreed_cap": d["cap"],
                                    "headcount": d["consented"], "participant_id": "ptc_1", "trip_party_id": "tp_1"} or None
        if "max(y.left_at)" in query:
            return {"at": d["canceled_at"]}
        if "min(arrived_at)" in query:
            return {"at": d["arrived_at"]}
        if "x.status = 'BOARDED'" in query:
            return d["boarded"]
        if "count(*)" in query:
            return {"n": d["riding"]}
        assert "DEPART_WITH_REMAINING" in query
        return d["decided"]

    async def rows(self, conn, query, *args):
        parties = {"call_a": self.data["rep"]} | self.data["others"]
        if "current_rep_id" in query:
            return [{"call_id": i, "current_rep_id": rep} for i, rep in parties.items()]
        return [{"call_id": i, "wait_limit_at": self.data["wait_limit"]} for i in args[0]]

    async def execute(self, *args):
        raise AssertionError("아무것도 쓰지 않는다")


BASIS = {"call_version": 5, "trip_version": 7, "headcount": 2, "cap_krw": 15000, "canceled_at": t("14:04:00"),
         "until": t("14:09:00"), "wait_limits": {"call_a": t("14:15:00")}}


class Reached(Exception):
    """모든 검사를 통과해 저장 단계에 닿았다."""


async def stop_before_writing(*args):
    raise RematchRefused("REACHED_PERSISTENCE")


def applied(monkeypatch, version=3, basis=BASIS, **over):
    store = Store(monkeypatch, **over)
    monkeypatch.setattr(rematch, "_release", stop_before_writing)
    with pytest.raises(RematchRefused) as caught:
        asyncio.run(apply_rematch(store, "call_a", "trip_1", "member_1", version, basis))
    return caught.value.reason, store


def test_apply_reaches_persistence_only_after_every_check_under_the_locks(monkeypatch):
    reason, store = applied(monkeypatch)
    assert reason == "REACHED_PERSISTENCE"
    assert store.locks == ["dispatch", "trip", "driver"]


def test_apply_takes_no_lock_for_an_outsider(monkeypatch):
    reason, store = applied(monkeypatch, member=False)
    assert (reason, store.locks) == ("NOT_CALL_REPRESENTATIVE", [])


@pytest.mark.parametrize("over, expected", [
    ({"rep": "ptc_9"}, "NOT_CALL_REPRESENTATIVE"),
    ({"trip_id": None}, "TRIP_NOT_ELIGIBLE"),
    ({"trip_id": "trip_2"}, "TRIP_NOT_ELIGIBLE"),
    ({"status": "REQUESTED"}, "TRIP_NOT_ELIGIBLE"),
    ({"status": "BOARDED"}, "TRIP_NOT_ELIGIBLE"),
    ({"trip_status": "IN_PROGRESS"}, "TRIP_NOT_ELIGIBLE"),
    ({"started_at": NOW}, "TRIP_NOT_ELIGIBLE"),
    ({"arrived_at": NOW}, "TRIP_NOT_ELIGIBLE"),
    ({"boarded": {"?column?": 1}}, "TRIP_NOT_ELIGIBLE"),
    ({"canceled_at": None}, "TRIP_NOT_ELIGIBLE"),
    ({"decided": {"?column?": 1}}, "ALREADY_DECIDED"),
    ({"state_version": 4}, "STATE_VERSION_CONFLICT"),
    ({"trip_version": 8}, "BASIS_CHANGED"),
    ({"riding": 1}, "HEADCOUNT_CHANGED"),
    ({"cap": None}, "CAP_MISSING"),
    ({"cap": 16000}, "BASIS_CHANGED"),
    ({"wait_limit": t("14:16:00")}, "BASIS_CHANGED"),
    ({"now": t("14:09:00")}, "WINDOW_CLOSED"),
])
def test_apply_rechecks_what_is_stored_under_the_lock(monkeypatch, over, expected):
    assert applied(monkeypatch, **over)[0] == expected


@pytest.mark.parametrize("version", [2, 3.0, "3", None])
def test_apply_needs_the_exact_state_version(monkeypatch, version):
    assert applied(monkeypatch, version=version)[0] == "STATE_VERSION_CONFLICT"


@pytest.mark.parametrize("basis", [None, {}, {"call_version": 5}])
def test_apply_needs_the_whole_basis(monkeypatch, basis):
    assert applied(monkeypatch, basis=basis)[0] == "BASIS_INSUFFICIENT"


def read(monkeypatch, **over):
    store = Store(monkeypatch, **over)
    return asyncio.run(read_state(store, "call_a", "trip_1", "member_1")), store


def test_apply_accepts_the_basis_made_from_the_shared_read(monkeypatch):
    state, store = read(monkeypatch)
    assert store.locks == []
    choice = {"decision": "REMATCH_WITH_CAP", "call_version": 5, "trip_version": 7, "confirmed_headcount": 2, "confirmed_cap_krw": 15000}
    found = precheck(state, choice, NOW)
    assert found == (None, BASIS)
    assert applied(monkeypatch, basis=found.basis)[0] == "REACHED_PERSISTENCE"


def test_apply_and_the_shared_read_refuse_when_another_party_is_still_on_the_trip(monkeypatch):
    others = {"call_c": "ptc_3"}
    assert applied(monkeypatch, others=others)[0] == "TRIP_NOT_ELIGIBLE"
    with pytest.raises(RematchRefused, match="TRIP_NOT_ELIGIBLE"):
        read(monkeypatch, others=others)


@pytest.mark.parametrize("over, reason", [({"member": False}, "NOT_CALL_REPRESENTATIVE"), ({"trip_id": "trip_2"}, "TRIP_NOT_ELIGIBLE"),
                                          ({"status": "BOARDED"}, "TRIP_NOT_ELIGIBLE"), ({"decided": {"?column?": 1}}, "ALREADY_DECIDED")])
def test_apply_and_the_shared_read_share_their_refusals(monkeypatch, over, reason):
    assert applied(monkeypatch, **over)[0] == reason
    with pytest.raises(RematchRefused, match=reason):
        read(monkeypatch, **over)


def test_apply_shared_read_tells_a_non_representative_nothing_more(monkeypatch):
    state, _ = read(monkeypatch, rep="ptc_9", others={"call_c": "ptc_3"}, status="BOARDED")
    assert precheck(state, {}, NOW) == ("NOT_CALL_REPRESENTATIVE", None)


def test_apply_keeps_the_condition_version_and_the_screen_version_apart(monkeypatch):
    state, _ = read(monkeypatch)
    assert (state["call_version"], state["state_version"], state["trip_version"]) == (5, 3, 7)
    assert applied(monkeypatch, version=5)[0] == "STATE_VERSION_CONFLICT"  # 기대 값은 화면 상태 버전과만 맞춘다
    assert applied(monkeypatch, basis=BASIS | {"call_version": 3})[0] == "BASIS_CHANGED"


@pytest.mark.parametrize("over, reason", [({"condition_version": 6}, "BASIS_CHANGED"), ({"state_version": 4}, "STATE_VERSION_CONFLICT"),
                                          ({"trip_version": 8}, "BASIS_CHANGED")], ids=["조건만", "화면 상태만", "운행만"])
def test_apply_refuses_when_any_one_version_moves(monkeypatch, over, reason):
    assert applied(monkeypatch, **over)[0] == reason


# --- 저장. 실제 스키마에서 확인한다

database = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture
def linked(w, monkeypatch):  # noqa: F811
    """test_dispatch_proposal의 같은 이름 fixture는 autouse라 가져오면 DB 없는 시험까지 DB를 요구한다. DB 시험만 요청해서 쓴다."""
    @asynccontextmanager
    async def connection():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    monkeypatch.setattr(proposals, "db", SimpleNamespace(connection=connection))
    proposals.connect_dispatch(DispatchPort())
    yield
    proposals.connect_dispatch(None)


@pytest.fixture
def left_alone(w, linked, monkeypatch):  # noqa: F811
    """C-1043 일행이 확정 뒤 취소해 C-1042 일행만 남은 운행."""
    monkeypatch.setattr(cancel, "db", proposals.db)
    book_benefits(w, "P1", "P2")
    w.trip = to_confirmed(w)
    leave(w, "P3", call="C-1043", trip_id=w.trip)
    return w


def rematch_now(w, who="P2"):
    async def go(c):
        state = await read_state(c, "C-1042", w.trip, w.member(who))
        choice = {"decision": "REMATCH_WITH_CAP", "call_version": state["call_version"], "trip_version": state["trip_version"],
                  "confirmed_headcount": state["headcount"], "confirmed_cap_krw": state["cap_krw"]}
        now = await rematch.repo.clock(c)
        found = precheck(state, choice, now)
        assert found.reason is None, found.reason
        await c.commit()
        async with c.transaction():
            return await apply_rematch(c, "C-1042", w.trip, w.member(who), state["state_version"], found.basis)
    return run(w, go)


@database
def test_the_choice_ends_the_trip_and_puts_the_call_back_without_touching_its_terms(left_alone):
    w = left_alone
    kept = "select agreed_cap, wait_limit_at, requested_at from calls where call_id = 'C-1042'"
    before, generation = w.sql(kept), w.one("select dispatch_generation from calls where call_id = 'C-1042'")
    done = rematch_now(w)
    canceled_at = w.one("select max(left_at) from trip_parties where call_id = 'C-1043'")
    assert (done["decision"], done["call_status"], done["trip_id"]) == ("REMATCH", "REQUESTED", w.trip)
    assert done["until"] == min(canceled_at + timedelta(minutes=5), before[0][1])
    assert done["dispatch_generation"] == generation + 1 == w.one("select dispatch_generation from calls where call_id = 'C-1042'")
    assert done["state_version"] == w.one("select state_version from calls where call_id = 'C-1042'")
    assert w.sql(kept) == before and returned(w) == {"P1": 0, "P2": 0}
    assert w.sql("select status, cancel_reason from trips") == [("CANCELED", "PARTY_REMATCH")]
    assert w.count("trip_parties", "left_at is null") == w.count("reservations", "status <> 'RELEASED'") == 0
    assert w.sql("select duty_status from shifts where shift_id = (select shift_id from trips)") == [("ONLINE",)]
    told = [e[4] for e in w.events("dispatch.canceled")]
    assert told and {(x["reason"], x["is_auto_rematching"]) for x in told} == {("PARTY_REMATCH", False)}


@database
def test_the_choice_is_saved_only_once(left_alone):
    w = left_alone
    rematch_now(w)
    with pytest.raises(RematchRefused) as caught:
        rematch_now(w)
    assert caught.value.reason == "TRIP_NOT_ELIGIBLE" and w.count("trip_events", "event_type = 'CANCELED'") == 1


@database
@pytest.mark.parametrize("minutes, found", [(4, ["C-1042"]), (5, [])], ids=["5분 전", "5분 뒤"])
def test_the_search_stops_five_minutes_after_the_other_party_left(left_alone, minutes, found):
    w = left_alone
    rematch_now(w)
    w.sql("update calls set wait_limit_at = clock_timestamp() + interval '1 hour' where call_id = 'C-1042'")
    w.sql("update trip_parties set left_at = clock_timestamp() - make_interval(mins => %s) where call_id = 'C-1043'", minutes)
    assert run(w, search.waiting_calls) == found
    assert w.statuses()["C-1042"] == "REQUESTED"  # 자동으로 취소하거나 출발시키지 않는다


@database
def test_the_call_that_went_back_still_ends_at_its_first_deadline(left_alone):
    w = left_alone
    rematch_now(w)
    w.sql("update calls set wait_limit_at = clock_timestamp() - interval '1 second' where call_id = 'C-1042'")

    async def close(c):
        return await cancel.close_expired_waiting(c)
    assert run(w, close) == 1 and w.statuses()["C-1042"] == "UNMATCHED"
    assert returned(w) != {"P1": 0, "P2": 0}


@pytest.mark.parametrize("now, is_saved", [("14:08:59", True), ("14:09:00", False), ("14:09:01", False)], ids=["직전", "정각", "직후"])
def test_nothing_is_written_once_the_window_has_closed_at_the_time_of_writing(monkeypatch, now, is_saved):
    """재검사와 쓰기 사이에 기한이 지난 경우다."""
    class Wrote(Exception):
        pass

    async def clock(conn):
        return t(now)

    async def load_calls(conn, ids):
        return {"call_a": {}}

    async def end_call(*args):
        raise Wrote
    for name, fake in (("clock", clock), ("load_calls", load_calls), ("end_call", end_call)):
        monkeypatch.setattr(rematch.repo, name, fake)
    with pytest.raises(Wrote if is_saved else RematchRefused) as caught:
        asyncio.run(rematch._release(None, {"trip_id": "trip_1", "shift_id": "shift_1"}, "call_a", "ptc_1", BASIS))
    assert is_saved or caught.value.reason == "WINDOW_CLOSED"


@database
def test_each_recipient_is_told_once_and_the_driver_reads_the_same_reason(left_alone):
    w = left_alone
    rematch_now(w)
    told = w.events("dispatch.canceled")
    assert sorted((kind, key) for _, kind, key, _, _ in told) == sorted(
        [("CALL", "C-1042"), ("SHIFT", w.one("select shift_id from trips"))])
    assert [(x["reason"], x["is_auto_rematching"]) for *_, x in told] == [("PARTY_REMATCH", False)] * 2
    seen = run(w, lambda c: driver_trip._read(c, "D-V1", w.trip))
    assert (seen["status"], seen["cancel_reason"]) == ("CANCELED", "PARTY_REMATCH")


@database
def test_a_failure_while_saving_leaves_everything_as_it_was(left_alone, monkeypatch):
    w = left_alone

    async def fail(*args):
        raise RuntimeError("저장 실패")
    monkeypatch.setattr(rematch.presence, "clear_presence", fail)
    before = everything(w)
    with pytest.raises(RuntimeError):
        rematch_now(w)
    assert everything(w) == before


@database
@pytest.mark.parametrize("first", ["재탐색", "무료 취소"])
def test_rematch_and_an_ordinary_cancel_leave_one_result(left_alone, first):
    w = left_alone
    state = run(w, lambda c: read_state(c, "C-1042", w.trip, w.member("P2")))
    basis = run(w, lambda c: _basis(c, state))

    async def choose(c):
        async with c.transaction():
            return await apply_rematch(c, "C-1042", w.trip, w.member("P2"), state["state_version"], basis)
    steps = [choose, leave(w, step=True, trip_id=w.trip)]
    order = steps if first == "재탐색" else steps[::-1]
    done = race(w, *order)
    assert not isinstance(done[0], Exception) and isinstance(done[1], (ApiError, RematchRefused)), done
    assert w.statuses()["C-1042"] == ("REQUESTED" if first == "재탐색" else "CANCELED")
    assert w.count("trip_events", "event_type = 'CANCELED'") == 1


async def _basis(c, state):
    choice = {"decision": "REMATCH_WITH_CAP", "call_version": state["call_version"], "trip_version": state["trip_version"],
              "confirmed_headcount": state["headcount"], "confirmed_cap_krw": state["cap_krw"]}
    return precheck(state, choice, await rematch.repo.clock(c)).basis


@database
@pytest.mark.parametrize("minutes, is_over", [(4, False), (5, True)], ids=["5분 전", "5분 뒤"])
def test_the_deadline_is_read_from_the_ended_trip(left_alone, minutes, is_over):
    w = left_alone
    assert run(w, lambda c: search.is_rematch_over(c, ["C-1042"])) is False  # 선택 전에는 재탐색이 아니다
    rematch_now(w)
    w.sql("update trip_parties set left_at = clock_timestamp() - make_interval(mins => %s) where call_id = 'C-1043'", minutes)
    assert run(w, lambda c: search.is_rematch_over(c, ["C-1042"])) is is_over


@database
def test_a_deadline_passed_while_holding_rolls_the_whole_proposal_back(w, linked, monkeypatch):  # noqa: F811
    chosen, asked = prepare(w), []
    before = everything(w)

    async def is_over(conn, call_ids):
        asked.append((sorted(call_ids), await rematch.repo.row(conn, "select count(*) as n from proposals")))
        return True
    monkeypatch.setattr(search, "is_rematch_over", is_over)
    done = propose(w, chosen)
    assert (done["outcome"], done["error"]) == ("REJECTED", "STALE_CANDIDATE")
    assert asked == [(["C-1042", "C-1043"], {"n": 1})]  # 제안을 만든 뒤에 확인한다
    assert everything(w) == before and counts(w)[0] == 0


@database
def test_a_saved_proposal_is_still_replayed_after_the_deadline(w, linked, monkeypatch):  # noqa: F811
    chosen = prepare(w)
    assert propose(w, chosen)["outcome"] == "APPLIED"

    async def is_over(conn, call_ids):
        return True
    monkeypatch.setattr(search, "is_rematch_over", is_over)
    assert propose(w, chosen)["outcome"] == "REPLAY"


@pytest.fixture
def recovery(left_alone, monkeypatch):
    """남은 대표(P2)가 앱에서 고르는 복구 선택 API."""
    w = left_alone

    @asynccontextmanager
    async def connection():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    for module in (auth, recovery_api):
        monkeypatch.setattr(module, "db", SimpleNamespace(connection=connection))
    monkeypatch.setenv("JWT_SECRET", "rematch-test-secret-0123456789abcdef")  # 시험용. CI의 단독 실행에는 값이 없다

    async def open_session():
        async with connection() as conn:
            return await sessions.open_session(conn, "customer", w.member("P2"))
    token = asyncio.run(open_session())["access_token"]
    app = FastAPI()
    http.install(app)
    app.include_router(recovery_api.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        def decide(body):
            return client.post("/api/v1/customer/calls/C-1042/recovery-decisions", json=body,
                               headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid.uuid4())})
        yield w, decide


@database
@pytest.mark.parametrize("decision", ["FREE_CANCEL", "DEPART_WITH_REMAINING"])
@pytest.mark.parametrize("first", ["재탐색", "앱 선택"])
def test_rematch_and_the_apps_choice_leave_one_result(recovery, first, decision):
    w, decide = recovery
    state = run(w, lambda c: read_state(c, "C-1042", w.trip, w.member("P2")))
    basis = run(w, lambda c: _basis(c, state))
    body = {"state_version": state["state_version"], "decision": decision}
    if decision == "DEPART_WITH_REMAINING":
        body |= {"confirmed_headcount": state["headcount"], "confirmed_cap_krw": state["cap_krw"]}

    async def choose(c):
        async with c.transaction():
            return await apply_rematch(c, "C-1042", w.trip, w.member("P2"), state["state_version"], basis)

    async def tap(_):
        return await asyncio.to_thread(decide, body)
    steps = [choose, tap]
    done = race(w, *(steps if first == "재탐색" else steps[::-1]))
    rematched, answered = done if first == "재탐색" else done[::-1]
    departs = w.count("trip_events", "event_type = 'DEPART_WITH_REMAINING'")
    if first == "재탐색":
        assert rematched["decision"] == "REMATCH" and answered.status_code == 409, (done, answered.text)
        assert w.statuses()["C-1042"] == "REQUESTED" and departs == 0
        return
    assert answered.status_code == 200 and isinstance(rematched, RematchRefused), (done, answered.text)
    is_cancel = decision == "FREE_CANCEL"
    assert w.statuses()["C-1042"] == ("CANCELED" if is_cancel else "CONFIRMED") and departs == (0 if is_cancel else 1)
    assert rematched.reason == ("TRIP_NOT_ELIGIBLE" if is_cancel else "ALREADY_DECIDED")
    assert w.count("trips", "cancel_reason = 'PARTY_REMATCH'") == 0


@database
@pytest.mark.parametrize("left, passes, closed", [(-1, False, True), (1, True, True), (60, False, False)],
                         ids=["확정 전에 지남", "저장 중 정각", "기한 안"])
def test_an_offer_made_before_the_deadline_is_not_confirmed_after_it(w, linked, monkeypatch, left, passes, closed):  # noqa: F811
    """기한 값만 대신 주고 저장과 마지막 확정 SQL은 실제로 돌린다."""
    to_requested(w)
    until = w.sql("select clock_timestamp() + make_interval(secs => %s)", left)[0][0]
    emit, close, reasons = rematch.repo.emit, rematch.repo.close_proposal, []

    async def read_until(conn, call_ids):
        return until

    async def slow_emit(conn, kind, *args):
        if passes and kind == "dispatch.assigned":  # 시험 시계는 멈춰 있어 저장 중에 정각으로 옮긴다. 거절하면 함께 되돌아간다
            await conn.execute("update fake.clock set at = %s", (until,))
        return await emit(conn, kind, *args)

    async def spy_close(conn, p, reason, now, detail=None, **rest):
        reasons.append(detail)
        return await close(conn, p, reason, now, detail, **rest)
    monkeypatch.setattr(search, "rematch_until", read_until)
    monkeypatch.setattr(rematch.repo, "emit", slow_emit)
    monkeypatch.setattr(rematch.repo, "close_proposal", spy_close)
    answer(w, "V1")
    if closed:
        assert reasons == ["REMATCH_WINDOW_CLOSED"]
        assert w.sql("select status, close_reason from proposals") == [("CLOSED", "RECHECK_FAILED")]
        assert w.sql("select count(*) from trips") == [(0,)] and w.sql("select count(*) from trip_parties") == [(0,)]
        assert w.sql("select count(*) from reservations where status <> 'RELEASED'") == [(0,)]
        assert w.count("outbox", "event_type = 'dispatch.assigned'") == 0
    else:
        assert reasons == [] and w.sql("select count(*) from trips") == [(1,)]


@database
@pytest.mark.parametrize("is_deadline_first", [False, True], ids=["취소 5분", "최초 마감"])
def test_the_absolute_deadline_is_the_earlier_of_the_two(left_alone, is_deadline_first):
    w = left_alone
    assert run(w, lambda c: search.rematch_until(c, ["C-1042"])) is None  # 선택 전에는 재탐색이 아니다
    rematch_now(w)
    if is_deadline_first:
        w.sql("update calls set wait_limit_at = clock_timestamp() + interval '1 minute' where call_id = 'C-1042'")
        expected = w.sql("select wait_limit_at from calls where call_id = 'C-1042'")[0][0]
    else:
        expected = w.sql("select left_at + interval '5 minutes' from trip_parties where call_id = 'C-1043'")[0][0]
    assert run(w, lambda c: search.rematch_until(c, ["C-1042"])) == expected


def recover_now(w, state_version=None):
    async def go(c):
        async with c.transaction():
            await rematch.repo.lock(c)
            state = await read_state(c, "C-1042", w.trip, w.member("P2"))
            found = {"participant_id": "P2", "trip_id": w.trip, "state_version": state_version or state["state_version"]}
            await rematch.recover(c, "C-1042", found)
    return run(w, go)


@database
def test_the_recovery_api_hook_saves_the_rematch(left_alone):
    w = left_alone
    recover_now(w)
    assert w.statuses()["C-1042"] == "REQUESTED" and w.sql("select cancel_reason from trips") == [("PARTY_REMATCH",)]


@database
def test_the_recovery_api_hook_refuses_with_an_existing_error_and_writes_nothing(left_alone):
    w = left_alone
    before = everything(w)
    with pytest.raises(ApiError) as caught:
        recover_now(w, state_version=999)
    assert (caught.value.status_code, caught.value.error) == (409, "STATE_VERSION_CONFLICT") and everything(w) == before


@database
@pytest.mark.parametrize("first", ["재탐색", "도착"])
def test_rematch_and_the_drivers_arrival_leave_one_result(left_alone, monkeypatch, first):
    """출발은 도착과 탑승 뒤에만 되므로 도착과의 경합이 재탐색을 가르는 경계다."""
    w = left_alone

    @asynccontextmanager
    async def connection():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    monkeypatch.setattr(trips_service, "db", SimpleNamespace(connection=connection))
    state = run(w, lambda c: read_state(c, "C-1042", w.trip, w.member("P2")))
    basis = run(w, lambda c: _basis(c, state))
    shift_version, bay, lat, lng = w.sql(
        "select s.state_version, r.bay_id, st_y(x.location::geometry), st_x(x.location::geometry) from trips t join shifts s using (shift_id)"
        " join reservations r on r.proposal_id = t.final_proposal_id join trip_stops x using (trip_id) where x.kind = 'PICKUP'")[0]
    body = ArrivalIn(state_version=shift_version, bay_id=bay, lat=lat, lng=lng, accuracy_meters=5)

    async def choose(c):
        async with c.transaction():
            return await apply_rematch(c, "C-1042", w.trip, w.member("P2"), state["state_version"], basis)

    async def arrive(_):
        return await trips_service.arrive("D-V1", w.trip, body)
    steps = [choose, arrive]
    done = race(w, *(steps if first == "재탐색" else steps[::-1]))
    rematched, arrived = done if first == "재탐색" else done[::-1]
    if first == "재탐색":
        assert rematched["decision"] == "REMATCH" and isinstance(arrived, ApiError), done
        assert w.sql("select count(*) from trip_stops where arrived_at is not null") == [(0,)]
    else:
        assert isinstance(rematched, RematchRefused) and arrived["trip_id"] == w.trip, done
        assert w.statuses()["C-1042"] == "CONFIRMED" and w.sql("select cancel_reason from trips") == [(None,)]
