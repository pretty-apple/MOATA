"""승차장 통제에 영향받는 미탑승 일행과 재동의 대상 판정 (#360). DB 없이 돈다."""
from datetime import datetime, timedelta, timezone

import pytest

from dispatch.pickup_reconsent import judge


def t(clock):
    return datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


NOW = t("13:00:00")
A, B = "C-A", "C-B"
TRIP = {"trip_id": "T-1", "version": 4, "status": "ASSIGNED", "zone_id": "Z-1", "bay_id": "B-1", "pickup_at": t("13:10:00"),
        "end_at": t("13:12:00")}
CONTROL = {"control_id": "K-1", "version": 2, "zone_id": "Z-1", "starts_at": t("13:05:00"), "ends_at": None}


def party(n, cap=15000, fare=12000, arrival="13:40:00", riders=("WAITING",)):
    return {"rep_id": f"ptc_{n}", "cap_krw": cap, "riders": {f"ptc_{n}{i or ''}": s for i, s in enumerate(riders)},
            "original": {"fare_krw": fare, "arrival_at": t(arrival)}}


def both(a=None, b=None):
    return {A: party(1, **(a or {})), B: party(2, **(b or {}))}


def quote(fare=12000, arrival="13:40:00"):
    return {"fare_krw": fare, "arrival_at": t(arrival)}


def place(a=None, b=None, **over):
    return {"zone_id": "Z-1", "bay_id": "B-2", "pickup_at": t("13:10:00"), "end_at": t("13:12:00"), "valid_until": t("13:03:00"),
            "quotes": {A: a or quote(), B: b or quote()}} | over


OTHER = {"zone_id": "Z-2", "bay_id": "B-9"}


def ask(parties=None, controls=(CONTROL,), alternatives=None, trip=None, now=NOW):
    return judge(TRIP | (trip or {}), both() if parties is None else parties, list(controls),
                 [place(**OTHER)] if alternatives is None else alternatives, now)


def nothing(found, state, reason):
    assert (found.state, found.reason, found.alternatives) == (state, reason, [])


def test_the_same_fare_and_time_need_no_new_consent():
    found = ask()
    assert (found.state, found.reason, sorted(found.affected), found.kept) == ("PROPOSABLE", None, [A, B], {})
    assert found.affected[A] == {"rep_id": "ptc_1", "cap_krw": 15000, "fare_krw": 12000, "arrival_at": t("13:40:00")}
    [alternative] = found.alternatives
    assert (alternative["zone_id"], alternative["bay_id"], alternative["valid_until"]) == ("Z-2", "B-9", t("13:03:00"))
    assert alternative["parties"][A] == {"rep_id": "ptc_1", "fare_krw": 12000, "arrival_at": t("13:40:00"), "reasons": []}
    assert found.basis == {"trip_id": "T-1", "trip_version": 4, "controls": [("K-1", 2)]}


@pytest.mark.parametrize("offered, reasons", [
    (quote(12001), ["FARE_INCREASED"]), (quote(arrival="13:40:01"), ["ARRIVAL_DELAYED"]),
    (quote(13000, "13:45:00"), ["FARE_INCREASED", "ARRIVAL_DELAYED"]), (quote(11000, "13:35:00"), []),
], ids=["1원 인상", "1초 지연", "둘 다", "더 싸고 빠름"])
def test_only_the_party_that_pays_more_or_arrives_later_is_asked_again(offered, reasons):
    [alternative] = ask(alternatives=[place(b=offered, **OTHER)]).alternatives
    assert (alternative["parties"][A]["reasons"], alternative["parties"][B]["reasons"]) == ([], reasons)


@pytest.mark.parametrize("over", [
    {"quotes": {A: quote(15001), B: quote()}}, {"quotes": {A: quote()}}, {"valid_until": NOW}, {"pickup_at": NOW},
    {"zone_id": "Z-1", "bay_id": "B-1"}, {"zone_id": "Z-1", "bay_id": "B-2"},
], ids=["상한 1원 초과", "한쪽 견적 없음", "만료 정각", "이미 지난 승차", "지금 칸", "통제된 구역"])
def test_an_unusable_alternative_is_not_offered(over):
    nothing(ask(alternatives=[place(**OTHER | over)]), "NOT_PROPOSABLE", "NO_VALID_ALTERNATIVE")


def test_without_any_alternative_nothing_is_offered():
    nothing(ask(alternatives=[]), "NOT_PROPOSABLE", "NO_VALID_ALTERNATIVE")


def test_every_usable_alternative_is_listed_in_a_fixed_order():
    places = [place(zone_id="Z-3", bay_id="B-7"), place(**OTHER)]
    assert [x["bay_id"] for x in ask(alternatives=places).alternatives] == ["B-9", "B-7"]  # 구역, 칸 순
    assert ask(alternatives=places[::-1]).alternatives == ask(alternatives=places).alternatives


def test_another_bay_of_the_same_zone_is_offered_when_only_the_bay_side_is_free():
    later = CONTROL | {"starts_at": t("13:11:00")}
    moved = place(pickup_at=t("13:08:00"), end_at=t("13:10:00"))
    assert ask(controls=[later], alternatives=[moved]).state == "PROPOSABLE"


@pytest.mark.parametrize("control", [
    {"zone_id": "Z-9"}, {"starts_at": t("13:12:00")}, {"starts_at": t("12:00:00"), "ends_at": t("13:10:00")},
    {"starts_at": t("12:00:00"), "ends_at": NOW},
], ids=["다른 구역", "정차 뒤 시작", "승차 때 끝남", "이미 끝남"])
def test_a_trip_the_control_does_not_touch_is_left_alone(control):
    nothing(ask(controls=[CONTROL | control]), "UNAFFECTED", "NOT_AFFECTED")


def test_without_a_control_comparing_zones_makes_no_proposal():
    nothing(ask(controls=[]), "UNAFFECTED", "NOT_AFFECTED")


@pytest.mark.parametrize("riders, why", [
    (("BOARDED",), "BOARDED"), (("ALIGHTED",), "BOARDED"), (("BOARDED", "WAITING"), "PARTIALLY_BOARDED"), (("NO_SHOW",), "NO_SHOW"),
])
def test_a_party_that_boarded_or_never_came_is_kept(riders, why):
    found = ask(both(a={"riders": riders}))
    assert (sorted(found.affected), found.kept) == ([B], {A: why})
    assert sorted(found.alternatives[0]["parties"]) == [B]


@pytest.mark.parametrize("status", ["CHECKED_IN", "PIN_VERIFIED", "RECHECK"])
def test_waiting_in_any_form_is_not_boarded(status):
    assert sorted(ask(both(a={"riders": (status,)})).affected) == [A, B]


def test_when_every_party_boarded_there_is_nothing_to_move():
    nothing(ask(both({"riders": ("BOARDED",)}, {"riders": ("BOARDED",)})), "UNAFFECTED", "NO_UNBOARDED_PARTY")


@pytest.mark.parametrize("status", ["IN_PROGRESS", "COMPLETED", "CANCELED"])
def test_only_a_trip_still_waiting_to_leave_is_judged(status):
    nothing(ask(trip={"status": status}), "UNAFFECTED", "TRIP_NOT_ACTIVE")


def test_the_same_control_twice_is_judged_once():
    found = ask(controls=[CONTROL, dict(CONTROL), CONTROL | {"control_id": "K-0", "version": 1}])
    assert found.basis["controls"] == [("K-0", 1), ("K-1", 2)] and len(found.alternatives) == 1


def test_one_control_reported_two_ways_is_not_guessed():
    nothing(ask(controls=[CONTROL, CONTROL | {"version": 3}]), "NOT_PROPOSABLE", "BASIS_INSUFFICIENT")


def test_a_single_party_without_an_agreed_cap_is_still_judged():
    alone = {A: party(1, cap=None)}
    assert ask(alone, alternatives=[place(quotes={A: quote(30000)}, **OTHER)]).state == "PROPOSABLE"


@pytest.mark.parametrize("change", [
    {"parties": both(a={"cap": None})},
    {"parties": both(a={"fare": None})},
    {"parties": both(a={"fare": True})},
    {"parties": both(a={"fare": 12000.0})},
    {"parties": both(a={"riders": ()})},
    {"parties": both(a={"riders": ("UNKNOWN",)})},
    {"parties": {A: party(1) | {"original": None}}},
    {"parties": {}},
    {"trip": {"version": 4.0}},
    {"trip": {"pickup_at": t("13:10:00").replace(tzinfo=None)}},
    {"trip": {"end_at": t("13:10:00")}},
    {"controls": [CONTROL | {"starts_at": None}]},
    {"controls": [{}]},
    {"now": NOW.replace(tzinfo=None)},
], ids=["동승 상한 없음", "최초 요금 없음", "요금 참거짓", "요금 실수", "탑승자 없음", "모르는 상태", "최초 제안 없음", "일행 없음",
        "버전 실수", "시간대 없음", "빈 정차", "통제 시작 없음", "빈 통제", "지금 시간대 없음"])
def test_missing_or_malformed_basis_changes_nothing(change):
    nothing(ask(**change), "NOT_PROPOSABLE", "BASIS_INSUFFICIENT")


def test_the_inputs_are_left_as_they_were():
    parties, alternatives = both(), [place(**OTHER)]
    found = ask(parties, alternatives=alternatives)
    found.alternatives[0]["parties"][A]["fare_krw"] = 0
    assert parties == both() and alternatives == [place(**OTHER)]


@pytest.mark.parametrize("rep", ["ptc_2", "ptc_9"], ids=["상대 일행 사람", "없는 사람"])
def test_the_representative_to_ask_belongs_to_that_party(rep):
    nothing(ask({A: party(1) | {"rep_id": rep}, B: party(2)}, alternatives=[place(a=quote(13000), **OTHER)]),
            "NOT_PROPOSABLE", "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("ends", ["13:10:30", "13:11:00"], ids=["역전", "빈 구간"])
def test_a_control_that_does_not_end_after_it_starts_is_not_believed(ends):
    nothing(ask(controls=[CONTROL | {"starts_at": t("13:11:00"), "ends_at": t(ends)}]), "NOT_PROPOSABLE", "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("nobody", [None, ""], ids=["없음", "빈 문자열"])
def test_a_representative_and_rider_missing_together_are_not_a_match(nobody):
    broken = party(1) | {"rep_id": nobody, "riders": {nobody: "WAITING"}}
    nothing(ask({A: broken, B: party(2)}, alternatives=[place(a=quote(13000), **OTHER)]), "NOT_PROPOSABLE", "BASIS_INSUFFICIENT")
