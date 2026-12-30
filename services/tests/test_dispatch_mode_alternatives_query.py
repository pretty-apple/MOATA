"""대기 중인 본인 호출의 대안 조회 (#308). #300 judge는 실제, 견적 공급과 #307 select는 주입한다."""
import asyncio
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import pytest

from dispatch.mode_alternatives import select as select_modes
from dispatch.mode_alternatives_query import query

NOW = datetime(2026, 12, 29, 4, 5, tzinfo=timezone.utc)
ASKED = NOW - timedelta(minutes=5)


class Selected(NamedTuple):
    discarded: str | None
    offers: list
    shortages: dict


def facts(**call):
    people = [{"participant_id": "P1", "member_id": "M1", "status": "ACTIVE", "phone_verified": True}]
    limits = {"headcount": 1, "taxi_type": "MEDIUM", "zone_id": "Z1", "ready_at": ASKED, "walk_limit": 5, "detour_limit": 5,
              "gender_rule": "ANY", "max_size": 2, "wait_limit": 30}
    base = {"call_id": "C1", "status": "REQUESTED", "mode": "EXTERNAL_POOL", "version": 1, "state_version": 3, "route_version": 1,
            "dispatch_generation": 2, "rep_id": "P1", "people": people, "limits": limits, "scheduled_at": None,
            "active_proposal_id": None, "requested_at": ASKED, "wait_limit_at": ASKED + timedelta(minutes=30),
            "parent_call_id": None, "payment_type": "CARD", "via": None}
    return {"call": base | call, "history": [], "has_follow_up": False, "has_driver_request": False, "has_hold": False,
            "has_trip": False, "route": None}


def ask(before=None, after=None, supplied=..., selected=None, member="M1", state_version=3, seen=None):
    states = [before or facts(), after or before or facts()]

    async def load():
        return states.pop(0), NOW

    async def supply(basis_by_mode):
        if seen is not None:
            seen.append(sorted(basis_by_mode))
        if isinstance(supplied, Exception):
            raise supplied
        if supplied is not ...:
            return supplied
        return {"candidates": {"SOLO": {"ref": "Q1"}}, "scope": ("E", "Z", "T"), "known_units": {"PARTY_TOTAL"}}

    def select(basis, current, open_modes, candidates, scope, known_units, now):
        if seen is not None:
            seen.append((basis, current, tuple(open_modes)))
        return selected or Selected(None, [{"mode": "SOLO", "ref": "Q1"}], {})

    return asyncio.run(query(load, supply, select, member, state_version))


def test_offers_come_from_the_modes_the_switch_judgment_allows():
    seen = []
    assert ask(seen=seen) == (None, [{"mode": "SOLO", "ref": "Q1"}], {})
    asked, (basis, current, modes) = seen
    assert asked == ["SOLO"] and modes == ("SOLO",)
    assert basis["mode"] == "EXTERNAL_POOL" and current["mode"] == "EXTERNAL_POOL" and basis["dispatch_generation"] == 2


@pytest.mark.parametrize("given, reason", [
    ({"member": "M9"}, "NOT_REPRESENTATIVE"),
    ({"state_version": 2}, "VERSION_CONFLICT"),
    ({"before": facts(status="CONFIRMED")}, "STATE_CHANGED"),
    ({"before": facts(active_proposal_id="prop-1")}, "OCCUPIED"),
    ({"before": facts(wait_limit_at=NOW, requested_at=NOW - timedelta(minutes=30))}, "WAIT_EXPIRED"),
    ({"supplied": RuntimeError("지도 장애")}, "SUPPLY_FAILED"),
    ({"after": facts(dispatch_generation=3)}, "BASIS_CHANGED"),
    ({"after": facts(status="CANCELED")}, "STATE_CHANGED"),
])
def test_stale_or_unavailable_answers_give_no_alternatives(given, reason):
    assert ask(**given) == (reason, [], {})


def test_no_eligible_target_is_a_normal_empty_answer_without_asking_for_quotes():
    seen = []
    assert ask(before=facts(payment_type="CASH"), seen=seen) == (None, [], {})
    assert seen == []


def test_filtered_out_candidates_are_a_normal_empty_answer():
    assert ask(selected=Selected(None, [], {})) == (None, [], {})


@pytest.mark.parametrize("shortages, reason", [({"SOLO": "MISSING"}, "SUPPLY_FAILED"), ({"SOLO": "EXPIRED"}, "SUPPLY_FAILED")])
def test_missing_data_is_not_reported_as_no_alternative(shortages, reason):
    assert ask(selected=Selected(None, [], shortages)) == (reason, [], shortages)


def test_selection_that_discards_everything_is_passed_on():
    assert ask(selected=Selected("WAIT_EXPIRED", [], {})) == ("WAIT_EXPIRED", [], {})


@pytest.mark.parametrize("state_version", [2, 3.0, "3", None])
@pytest.mark.parametrize("before", [facts(), facts(payment_type="CASH")])
def test_old_or_non_integer_version_never_gets_an_empty_answer(before, state_version):
    assert ask(before=before, state_version=state_version) == ("VERSION_CONFLICT", [], {})


@pytest.mark.parametrize("supplied", [
    None, {}, [], {"candidates": None, "scope": (), "known_units": set()}, {"candidates": {}, "scope": ()}])
def test_malformed_supply_is_a_supply_failure(supplied):
    assert ask(supplied=supplied) == ("SUPPLY_FAILED", [], {})


@pytest.mark.parametrize("over, expected", [
    ({}, (None, ["SOLO"], {})),
    ({"within_limits": False}, (None, [], {})),
    ({"amount": None}, ("SUPPLY_FAILED", [], {"SOLO": "INCOMPLETE"})),
    ({"quote_expires_at": NOW}, ("SUPPLY_FAILED", [], {"SOLO": "EXPIRED"})),
], ids=["대안 있음", "제한에 걸림", "금액 없음", "견적 만료"])
def test_the_real_selection_accepts_what_the_query_gives(over, expected):
    scope, later = ("E", "Z", "T"), NOW + timedelta(minutes=1)
    quote = {"ref": "Q1", "duration_seconds": 900, "amount": 12000, "amount_unit": "PARTY_TOTAL", "quote_expires_at": later,
             "forecast_expires_at": later, "forecast_scope": scope, "within_limits": True} | over

    async def load():
        return facts(), NOW

    async def supply(basis_by_mode):
        return {"candidates": {"SOLO": quote}, "scope": scope, "known_units": {"PARTY_TOTAL"}}

    answer = asyncio.run(query(load, supply, select_modes, "M1", 3))
    assert (answer.reason, [offer["mode"] for offer in answer.offers], answer.shortages) == expected
