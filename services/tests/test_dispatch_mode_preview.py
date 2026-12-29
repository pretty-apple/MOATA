"""#301 전환 견적 계산과 재검사. 판정·견적 공급을 주입하며 DB를 쓰지 않는다."""
import asyncio
import copy

import pytest
from test_dispatch_conversion_rules import MATE, REP, call, facts, pair, t

from dispatch.mode_preview import preview, recheck

NOW = t("14:08:30")


def quote(**changes):
    return {"amount_krw": 12000, "duration_seconds": 900, "headcount": 1, "quote_ref": "FARE-1", "valid_until": t("14:11:00"),
            "route_plan_id": None, "route_version": 2, "quote_id": "q_opaque", "issued_at": t("14:08:30"),
            "rep_id": "ptc_call_1_0", "policy_version": "P-3", "own_amount_krw": 9000} | changes


def ask(target="SOLO", given=None, then=None, supplied=None, version=4, member=REP, times=(NOW, NOW)):
    """given은 공급 전, then은 공급 후에 읽은 값이다."""
    given = facts() if given is None else given
    reads = iter([(given, times[0]), (given if then is None else then, times[1])])
    asked = []

    async def load():
        return next(reads)

    async def supply(basis):
        asked.append(basis)
        if isinstance(supplied, Exception):
            raise supplied
        return quote() if supplied is None else supplied
    return asyncio.run(preview(load, supply, member, version, target)), asked


def test_an_allowed_change_returns_what_the_representative_agrees_to():
    got, asked = ask()
    basis = got.data.pop("basis")
    assert got.reason is None and got.data == {
        "call_id": "call_1", "target_mode": "SOLO", "headcount": 1, "amount_krw": 12000, "own_amount_krw": 9000, "duration_seconds": 900,
        "quote_id": "q_opaque", "quote_ref": "FARE-1", "policy_version": "P-3", "rep_id": "ptc_call_1_0", "state_version": 4,
        "route_plan_id": None, "route_version": 2, "valid_until": t("14:09:30")}
    assert basis == asked[0]
    assert asked[0]["call_id"] == "call_1"


@pytest.mark.parametrize("supplied, at, until", [
    (quote(), "14:08:30", "14:09:30"),
    (quote(valid_until=t("14:09:00")), "14:08:30", "14:09:00"),
    (quote(issued_at=t("14:14:30"), valid_until=t("14:30:00")), "14:14:30", "14:15:00"),
], ids=["발급 60초", "원견적 기한", "최초 마감"])
def test_the_earliest_of_the_three_deadlines_ends_the_quote(supplied, at, until):
    got, _ = ask(supplied=supplied, times=(t(at), t(at)))
    assert got.data["valid_until"] == t(until)


def test_a_party_quote_follows_the_confirmed_route():
    got, _ = ask("PARTY_ONLY", pair(), supplied=quote(headcount=2, route_plan_id="rtp_1", rep_id="ptc_call_1_0"))
    assert (got.reason, got.data["headcount"], got.data["route_plan_id"]) == (None, 2, "rtp_1")


@pytest.mark.parametrize("kw, reason", [
    ({"member": MATE}, "NOT_REPRESENTATIVE"), ({"given": facts(has_driver_request=True)}, "OCCUPIED"),
    ({"version": 3}, "VERSION_CONFLICT"), ({"version": True}, "VERSION_CONFLICT"),
    ({"times": (t("14:15:00"), t("14:15:00"))}, "WAIT_EXPIRED"),
], ids=["타인", "기사 요청 중", "옛 버전", "버전 모양", "최초 마감 정각"])
def test_a_refused_call_asks_for_no_quote(kw, reason):
    got, asked = ask(**kw)
    assert (got.reason, got.data, asked) == (reason, None, [])


@pytest.mark.parametrize("supplied", [
    quote(quote_ref=None), quote(quote_ref=" "), quote(valid_until=None), quote(valid_until=t("14:11:00").replace(tzinfo=None)),
    quote(amount_krw=None), quote(amount_krw=0), quote(amount_krw=12000.0), quote(amount_krw=True), quote(duration_seconds=0),
    quote(headcount=2), quote(route_version=1), quote(route_plan_id="rtp_9"), {}, "quote",
    quote(quote_id=None), quote(quote_id=" "), quote(issued_at=None), quote(issued_at=t("14:08:31")), quote(rep_id="ptc_other"),
    quote(policy_version=None), quote(policy_version=" "), quote(own_amount_krw=None), quote(own_amount_krw=-1),
], ids=["참조 없음", "참조 공백", "기한 없음", "시간대 없음", "금액 없음", "0원", "실수 금액", "불리언 금액", "0초",
        "인원 다름", "경로 버전 다름", "없는 경로안", "빈 응답", "모양 다름",
        "견적 ID 없음", "견적 ID 공백", "발급 시각 없음", "미래 발급", "다른 대표", "정책 없음", "정책 공백", "본인액 없음", "본인액 음수"])
def test_an_incomplete_or_mismatched_quote_is_held_back(supplied):
    got, _ = ask(supplied=supplied)
    assert (got.reason, got.data) == ("QUOTE_INVALID", None)


def test_a_supplier_failure_is_not_an_old_quote():
    got, _ = ask(supplied=RuntimeError())
    assert (got.reason, got.data) == ("SUPPLY_FAILED", None)


def changed(**over):
    after = facts()
    after["call"] |= over
    return after


@pytest.mark.parametrize("then, reason", [
    (changed(version=4), "BASIS_CHANGED"), (changed(state_version=5), "BASIS_CHANGED"), (changed(dispatch_generation=6), "BASIS_CHANGED"),
    (changed(status="PROVISIONAL"), "STATE_CHANGED"), (facts(has_trip=True), "OCCUPIED"),
    (facts(call(people=(MATE,))), "NOT_REPRESENTATIVE"),
], ids=["조건 변경", "화면 상태", "세대", "수락 경합", "운행 생김", "대표 교체"])
def test_a_change_during_supply_discards_the_quote(then, reason):
    got, _ = ask(then=then)
    assert (got.reason, got.data) == (reason, None)


@pytest.mark.parametrize("at, reason", [("14:09:30", "QUOTE_EXPIRED"), ("14:15:00", "WAIT_EXPIRED")], ids=["견적 기한 정각", "최초 마감 정각"])
def test_time_reached_during_supply_discards_the_quote(at, reason):
    got, _ = ask(times=(NOW, t(at)))
    assert (got.reason, got.data) == (reason, None)


def test_the_facts_are_not_modified():
    given = facts()
    before = copy.deepcopy(given)
    ask(given=given)
    assert given == before


def agree(supplied=None, given=None, at="14:09:00", quote_id="q_opaque", total=12000, member=REP, version=4):
    """보여 준 견적에 대표가 동의한 시점의 재검사."""
    shown = ask()[0].data
    before = copy.deepcopy(shown)
    given = facts() if given is None else given

    async def load():
        return given, t(at)

    async def supply(basis):
        return quote(quote_id="q_next", quote_ref="FARE-2", issued_at=t(at)) if supplied is None else supplied(at)
    got = asyncio.run(recheck(load, supply, member, version, shown, quote_id, total))
    assert shown == before
    return got


def now_quote(**changes):
    return lambda at: quote(issued_at=t(at), quote_ref="FARE-2", **changes)


def test_consent_keeps_the_agreed_quote_and_its_deadline():
    got = agree()
    assert got.reason is None
    assert (got.data["quote_id"], got.data["valid_until"], got.data["quote_ref"]) == ("q_opaque", t("14:09:30"), "FARE-2")


def test_a_lower_price_under_the_same_conditions_is_accepted():
    got = agree(now_quote(amount_krw=11000, own_amount_krw=8000))
    assert (got.reason, got.data["amount_krw"], got.data["own_amount_krw"]) == (None, 11000, 8000)


@pytest.mark.parametrize("changes, reason", [
    ({"amount_krw": 12001}, "PRICE_INCREASED"), ({"own_amount_krw": 9001}, "PRICE_INCREASED"),
    ({"amount_krw": 11000, "own_amount_krw": 9001}, "PRICE_INCREASED"), ({"policy_version": "P-4"}, "QUOTE_CHANGED"),
], ids=["총액 인상", "본인액 증가", "총액은 내리고 본인액 증가", "정책 변경"])
def test_a_worse_or_different_price_needs_a_new_consent(changes, reason):
    got = agree(now_quote(**changes))
    assert (got.reason, got.data) == (reason, None)


@pytest.mark.parametrize("kw, reason", [
    ({"at": "14:09:30"}, "QUOTE_EXPIRED"), ({"quote_id": "q_other"}, "QUOTE_INVALID"), ({"total": 11999}, "QUOTE_INVALID"),
    ({"member": MATE}, "NOT_REPRESENTATIVE"), ({"version": 3}, "VERSION_CONFLICT"),
    ({"given": changed(dispatch_generation=6)}, "BASIS_CHANGED"),
], ids=["기한 정각", "다른 견적 ID", "확인한 총액 다름", "타인", "옛 버전", "조건 근거 변경"])
def test_consent_is_refused_without_the_shown_grounds(kw, reason):
    got = agree(**kw)
    assert (got.reason, got.data) == (reason, None)


def test_a_newer_quote_that_ends_sooner_shortens_the_deadline():
    got = agree(now_quote(valid_until=t("14:09:10")))
    assert (got.reason, got.data["quote_id"], got.data["valid_until"]) == (None, "q_opaque", t("14:09:10"))


@pytest.mark.parametrize("supplied", [quote(own_amount_krw=12001), quote(headcount=True), quote(headcount=1.0), quote(route_version=2.0)],
                         ids=["본인액이 총액 초과", "불리언 인원", "실수 인원", "실수 경로 버전"])
def test_first_quote_numbers_are_exact_integers_within_the_total(supplied):
    got, _ = ask(supplied=supplied)
    assert (got.reason, got.data) == ("QUOTE_INVALID", None)


@pytest.mark.parametrize("changes", [{"amount_krw": 8000}, {"headcount": True}, {"route_version": 2.0}],
                         ids=["총액이 본인액 미만", "불리언 인원", "실수 경로 버전"])
def test_a_recalculated_quote_is_checked_the_same_way(changes):
    got = agree(now_quote(**changes))
    assert (got.reason, got.data) == ("QUOTE_INVALID", None)


def test_the_own_amount_may_be_the_whole_total_or_nothing():
    assert [ask(supplied=quote(own_amount_krw=own))[0].reason for own in (0, 12000)] == [None, None]


@pytest.mark.parametrize("total", [12000.0, "12000", None], ids=["실수", "문자열", "없음"])
def test_the_confirmed_total_is_an_integer(total):
    got = agree(total=total)
    assert (got.reason, got.data) == ("QUOTE_INVALID", None)
