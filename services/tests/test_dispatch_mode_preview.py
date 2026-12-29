"""#301 전환 견적 계산과 재검사. 판정·견적 공급을 주입하며 DB를 쓰지 않는다."""
import asyncio
import copy

import pytest
from test_dispatch_conversion_rules import MATE, REP, call, facts, pair, t

from dispatch.mode_preview import preview

NOW = t("14:08:30")


def quote(**changes):
    return {"amount_krw": 12000, "duration_seconds": 900, "headcount": 1, "quote_ref": "QR-1", "valid_until": t("14:11:00"),
            "route_plan_id": None, "route_version": 2} | changes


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
    assert got.reason is None and got.data == {
        "call_id": "call_1", "target_mode": "SOLO", "headcount": 1, "amount_krw": 12000, "duration_seconds": 900,
        "quote_ref": "QR-1", "state_version": 4, "route_plan_id": None, "valid_until": t("14:11:00")}
    assert asked[0]["call_id"] == "call_1"


def test_the_first_deadline_ends_the_quote_before_its_own_expiry():
    got, _ = ask(supplied=quote(valid_until=t("14:30:00")))
    assert got.data["valid_until"] == t("14:15:00")


def test_a_party_quote_follows_the_confirmed_route():
    got, _ = ask("PARTY_ONLY", pair(), supplied=quote(headcount=2, route_plan_id="rtp_1"))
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
], ids=["참조 없음", "참조 공백", "기한 없음", "시간대 없음", "금액 없음", "0원", "실수 금액", "불리언 금액", "0초",
        "인원 다름", "경로 버전 다름", "없는 경로안", "빈 응답", "모양 다름"])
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


@pytest.mark.parametrize("at, reason", [("14:11:00", "QUOTE_EXPIRED"), ("14:15:00", "WAIT_EXPIRED")], ids=["견적 기한 정각", "최초 마감 정각"])
def test_time_reached_during_supply_discards_the_quote(at, reason):
    got, _ = ask(times=(NOW, t(at)))
    assert (got.reason, got.data) == (reason, None)


def test_the_facts_are_not_modified():
    given = facts()
    before = copy.deepcopy(given)
    ask(given=given)
    assert given == before
