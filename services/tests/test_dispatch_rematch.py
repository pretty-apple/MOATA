import asyncio
from datetime import datetime, timedelta

import pytest

from dispatch import rematch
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


def applied(monkeypatch, version=3, basis=BASIS, **over):
    store = Store(monkeypatch, **over)
    with pytest.raises(RematchRefused) as caught:
        asyncio.run(apply_rematch(store, "call_a", "trip_1", "member_1", version, basis))
    return caught.value.reason, store


def test_apply_stops_before_writing_even_when_every_check_passes(monkeypatch):
    reason, store = applied(monkeypatch)
    assert reason == "PERSISTENCE_UNAVAILABLE"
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
    assert applied(monkeypatch, basis=found.basis)[0] == "PERSISTENCE_UNAVAILABLE"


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
