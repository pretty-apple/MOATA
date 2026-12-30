from datetime import datetime

import pytest

from dispatch.mode_alternatives import select


def t(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


NOW = t("14:05:00")
CURRENT = {"call_id": "call_1", "mode": "EXTERNAL_POOL", "status": "REQUESTED", "version": 3, "state_version": 4, "route_version": 2,
           "dispatch_generation": 5}
BASIS = CURRENT | {"wait_limit_at": t("14:15:00")}
SCOPE = ("event_1", "ZONE-A", "2026-12-29T14:00")
OPEN = ("SOLO", "PARTY_ONLY")
UNITS = ("PER_CALL",)  # 시험용 값. 실제 단위는 #301이 정한다


def candidate(**over):
    return {"ref": "quote_1", "duration_seconds": 900, "amount": 12000, "amount_unit": "PER_CALL", "quote_expires_at": t("14:08:00"),
            "forecast_expires_at": t("14:10:00"), "forecast_scope": SCOPE, "within_limits": True} | over


def ask(candidates=None, current=CURRENT, basis=BASIS, open_modes=OPEN, now=NOW, scope=SCOPE):
    found = {"SOLO": candidate(), "PARTY_ONLY": candidate(ref="quote_2")} if candidates is None else candidates
    return select(basis, current, open_modes, found, scope, UNITS, now)


def test_each_open_mode_is_offered_until_the_earliest_of_its_three_deadlines():
    result = ask({"SOLO": candidate(), "PARTY_ONLY": candidate(ref="quote_2", forecast_expires_at=t("14:06:00"))})
    assert (result.discarded, result.shortages) == (None, {})
    assert result.offers == [
        {"mode": "PARTY_ONLY", "ref": "quote_2", "duration_seconds": 900, "amount": 12000, "amount_unit": "PER_CALL", "expires_at": t("14:06:00")},
        {"mode": "SOLO", "ref": "quote_1", "duration_seconds": 900, "amount": 12000, "amount_unit": "PER_CALL", "expires_at": t("14:08:00")},
    ]
    late = ask({"SOLO": candidate(quote_expires_at=t("14:30:00"), forecast_expires_at=t("14:30:00"))}, open_modes=("SOLO",))
    assert late.offers[0]["expires_at"] == t("14:15:00")


@pytest.mark.parametrize("key", ["quote_expires_at", "forecast_expires_at"])
def test_a_deadline_reached_exactly_is_a_shortage_and_leaves_the_other_mode(key):
    result = ask({"SOLO": candidate(**{key: NOW}), "PARTY_ONLY": candidate()})
    assert (result.shortages, [o["mode"] for o in result.offers]) == ({"SOLO": "EXPIRED"}, ["PARTY_ONLY"])
    assert ask({"SOLO": candidate(**{key: t("14:05:00.000001")})}, open_modes=("SOLO",)).offers


def test_the_first_deadline_closes_everything():
    assert ask(now=t("14:14:59")).discarded is None
    assert ask(now=t("14:15:00")) == ("WAIT_EXPIRED", [], {})


@pytest.mark.parametrize("over", [{"status": "PROVISIONAL"}, {"version": 4}, {"state_version": 5}, {"route_version": 3},
                                  {"dispatch_generation": 6}, {"mode": "SOLO"}, {"call_id": "call_2"}])
def test_any_change_of_the_call_discards_the_whole_result(over):
    assert ask(current=CURRENT | over) == ("BASIS_CHANGED", [], {})


def test_the_present_mode_and_modes_that_are_not_open_are_left_out():
    found = {"EXTERNAL_POOL": candidate(), "SOLO": candidate(), "PARTY_ONLY": candidate()}
    result = ask(found, open_modes=("SOLO", "EXTERNAL_POOL"))
    assert ([o["mode"] for o in result.offers], result.shortages) == (["SOLO"], {})


def test_only_normal_rejections_give_an_empty_list_without_a_shortage():
    result = ask({"SOLO": candidate(within_limits=False), "PARTY_ONLY": candidate(within_limits=False)})
    assert result == (None, [], {})


@pytest.mark.parametrize("given, reason", [
    (None, "MISSING"),
    (candidate(within_limits=None), "INCOMPLETE"),
    (candidate(ref=""), "INCOMPLETE"),
    (candidate(amount=None), "INCOMPLETE"),
    (candidate(amount=-1), "INCOMPLETE"),
    (candidate(amount=True), "INCOMPLETE"),
    (candidate(amount_unit=None), "INCOMPLETE"),
    (candidate(duration_seconds=1.5), "INCOMPLETE"),
    (candidate(quote_expires_at=None), "INCOMPLETE"),
    (candidate(forecast_expires_at=t("14:10:00").replace(tzinfo=None)), "INCOMPLETE"),
    ({"ref": "quote_1"}, "INCOMPLETE"),
    (candidate(forecast_scope=("event_1", "ZONE-B", SCOPE[2])), "FORECAST_MISMATCH"),
], ids=["공급 없음", "제한 판단 없음", "참조 없음", "금액 없음", "음수 금액", "참은 금액이 아니다", "단위 불명", "소수 시간", "견적 기한 없음",
        "시간대 없는 기한", "항목 누락", "다른 구역 예측"])
def test_a_mode_with_missing_data_says_so_and_does_not_hide_the_other(given, reason):
    found = {"PARTY_ONLY": candidate()} | ({} if given is None else {"SOLO": given})
    result = ask(found)
    assert (result.discarded, result.shortages, [o["mode"] for o in result.offers]) == (None, {"SOLO": reason}, ["PARTY_ONLY"])


@pytest.mark.parametrize("over", [{"basis": {}}, {"basis": BASIS | {"wait_limit_at": None}}, {"current": {}},
                                  {"now": NOW.replace(tzinfo=None)}])
def test_without_a_basis_nothing_is_offered(over):
    assert ask(**over) == ("BASIS_INSUFFICIENT", [], {})


def test_selecting_changes_nothing_and_repeats_exactly():
    found = {"SOLO": candidate()}
    before = repr(found)
    assert ask(found) == ask(found) and repr(found) == before


@pytest.mark.parametrize("given, reason", [
    ("timeout", "INCOMPLETE"), (["quote_1"], "INCOMPLETE"), (7, "INCOMPLETE"), (True, "INCOMPLETE"),
    (candidate(amount_unit="PER_MOON"), "UNKNOWN_UNIT"),
    (candidate(amount_unit=["PER_CALL"]), "INCOMPLETE"),
    (candidate(forecast_scope=None), "INCOMPLETE"),
    (candidate(forecast_scope=("event_1", "ZONE-A")), "INCOMPLETE"),
    (candidate(forecast_scope=("event_1", None, SCOPE[2])), "INCOMPLETE"),
    (candidate(forecast_scope=("event_1", "", SCOPE[2])), "INCOMPLETE"),
    (candidate(forecast_scope="abc"), "INCOMPLETE"),
], ids=["문자 응답", "목록 응답", "숫자 응답", "참 응답", "근거 없는 단위", "단위가 목록", "범위 없음", "범위 두 칸", "구역 없음", "빈 구역", "문자 범위"])
def test_a_broken_answer_stays_in_its_own_mode(given, reason):
    result = ask({"SOLO": given, "PARTY_ONLY": candidate()})
    assert (result.discarded, result.shortages, [o["mode"] for o in result.offers]) == (None, {"SOLO": reason}, ["PARTY_ONLY"])


@pytest.mark.parametrize("scope", [None, (), ("event_1", "ZONE-A"), (None, None, None), ("event_1", "", "x")])
def test_an_incomplete_current_scope_matches_no_forecast(scope):
    assert ask({"SOLO": candidate(forecast_scope=scope)}, scope=scope) == ("BASIS_INSUFFICIENT", [], {})


@pytest.mark.parametrize("units", ["PER_CALL", "CALL", "", None, {"PER_CALL": 1}, ("PER_CALL", None), ("PER_CALL", "")],
                         ids=["문자열 하나", "부분 문자열", "빈 문자열", "없음", "사전", "빈 값 섞임", "빈 단위 섞임"])
def test_known_units_must_be_a_collection_of_units(units):
    found = {"SOLO": candidate(amount_unit="CALL"), "PARTY_ONLY": candidate()}
    assert select(BASIS, CURRENT, OPEN, found, SCOPE, units, NOW) == ("BASIS_INSUFFICIENT", [], {})


@pytest.mark.parametrize("units", [("PER_CALL",), ["PER_CALL"], {"PER_CALL"}, frozenset({"PER_CALL"})])
def test_only_an_exact_unit_of_the_collection_is_known(units):
    found = {"SOLO": candidate(amount_unit="CALL"), "PARTY_ONLY": candidate()}
    result = select(BASIS, CURRENT, OPEN, found, SCOPE, units, NOW)
    assert (result.shortages, [o["mode"] for o in result.offers]) == ({"SOLO": "UNKNOWN_UNIT"}, ["PARTY_ONLY"])
