"""예약 기사 순차 요청의 다음 차례 판정 (#348). DB 없이 돈다."""
import os
from datetime import datetime, timedelta, timezone

import pytest
from test_dispatch_store import dsn, hold_alone, run, w  # noqa: F401

from dispatch import expiry, rules
from dispatch.reservation_request import next_turn, read_hold

SECOND = timedelta(seconds=1)


def t(clock):
    return datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


T, OPENS, NOW = t("13:10:40"), t("13:00:40"), t("13:05:00")
SAME = {"call_id": "C-1", "version": 2, "dispatch_generation": 3, "scheduled_at": T, "taxi_type": "MEDIUM", "seat_count": 2}
HOLD = SAME | {"proposal_id": "P-1", "status": "DRIVER_PENDING", "zone_id": "Z-1", "expires_at": t("13:09:00"), "quote_valid_until": t("13:09:30"),
               "bay_status": "HELD", "bay_expires_at": t("13:09:00")}
RESERVATION = SAME | {"status": "REQUESTED"}
WINDOW = {"opens_at": OPENS, "closes_at": T}


def driver(n, **over):
    return {"driver_id": f"drv_{n}", "shift_id": f"sh_{n}", "vehicle_id": f"v_{n}", "approval_status": "APPROVED", "driver_status": "ACTIVE",
            "is_pool_dispatch_enabled": False, "duty_status": "ONLINE", "has_trip": False, "asked_by": None, "vehicle_status": "ACTIVE",
            "taxi_type": "MEDIUM", "is_same_driver": True, "is_same_vehicle": True, "valid_from": t("00:00:00"), "valid_to": None,
            "capacity": 4, "vehicle_capacity": 4, "recorded_at": NOW, "seq": 1, "zone_id": None, "phase": None, "arrived_at": None} | over


def etas(*drivers, at="13:08:00", status="OK", computed=NOW):
    return {"etas": {(d["shift_id"], "Z-1"): {"recorded_at": d["recorded_at"], "seq": d["seq"], "status": status, "computed_at": computed,
                                              "eta": t(at)} for d in drivers}}


def tried(n, decision="DECLINED", closed=True, until="13:04:00", who=None):
    return {"attempt_no": n, "driver_id": f"drv_{who or n}", "expires_at": t(until), "closed_at": t("13:03:00") if closed else None,
            "decision": decision if closed else None}


def turn(hold=None, reservation=None, attempts=(), drivers=None, supply=None, now=NOW, window=WINDOW):
    drivers = [driver(1)] if drivers is None else drivers
    fresh = [{**d, "recorded_at": now} if d["recorded_at"] == NOW else d for d in drivers]
    return next_turn(HOLD | (hold or {}), RESERVATION | (reservation or {}), window, list(attempts), fresh, supply or etas(*fresh, computed=now), now)


def done(found, action, reason, closes=None):
    assert (found.action, found.reason, found.shift_id, found.closes) == (action, reason, None, closes)


def test_the_first_request_goes_to_one_driver():
    found = turn(drivers=[driver(1), driver(2)])
    assert (found.action, found.shift_id, found.attempt_no, found.respond_by, found.closes) == ("ASK", "sh_1", 1, NOW + 15 * SECOND, None)


@pytest.mark.parametrize("kind", ["MEDIUM", "DELUXE"])
def test_only_a_car_of_the_reserved_type_is_asked(kind):
    other = "DELUXE" if kind == "MEDIUM" else "MEDIUM"
    found = turn({"taxi_type": kind}, {"taxi_type": kind}, drivers=[driver(1, taxi_type=other), driver(2, taxi_type=kind)])
    assert found.shift_id == "sh_2"
    done(turn({"taxi_type": kind}, {"taxi_type": kind}, drivers=[driver(1, taxi_type=other)]), "RELEASE", "NO_DRIVER")


@pytest.mark.parametrize("over", [
    {"capacity": 1}, {"vehicle_capacity": 1}, {"duty_status": "OFFLINE"}, {"has_trip": True}, {"asked_by": "P-9"},
    {"recorded_at": NOW - 31 * SECOND}, {"approval_status": "PENDING"},
], ids=["등록 정원", "차량 정원", "영업 종료", "운행 중", "다른 요청", "오래된 위치", "미승인"])
def test_a_car_that_cannot_take_it_is_skipped(over):
    assert turn(drivers=[driver(1, **over), driver(2)]).shift_id == "sh_2"


@pytest.mark.parametrize("eta, action", [("13:10:39", "ASK"), ("13:10:40", "ASK"), ("13:10:41", "RELEASE")], ids=["직전", "정각", "지각"])
def test_the_driver_must_reach_the_pickup_by_the_reserved_time(eta, action):
    car = driver(1)
    assert turn(drivers=[car], supply=etas(car, at=eta)).action == action


def test_an_unknown_arrival_time_waits_instead_of_giving_up():
    done(turn(supply={"etas": {}}), "DEFER", "ETA_UNKNOWN")


@pytest.mark.parametrize("now, respond_by", [("13:08:44", "13:08:59"), ("13:08:45", "13:09:00"), ("13:08:59", "13:09:00")])
def test_the_reply_is_never_later_than_the_hold(now, respond_by):
    assert turn(now=t(now)).respond_by == t(respond_by)


def test_the_reply_stops_at_the_quote_and_at_the_reserved_time():
    assert turn({"quote_valid_until": t("13:08:50"), }, now=t("13:08:45")).respond_by == t("13:08:50")
    late = {"expires_at": t("13:12:00"), "quote_valid_until": t("13:12:00"), "bay_expires_at": t("13:12:00")}
    found = turn(late, now=t("13:10:30"))
    assert (found.action, found.respond_by) == ("ASK", T)


def test_the_last_seconds_past_the_saved_limit_are_still_open():
    late = {"expires_at": t("13:12:00"), "quote_valid_until": t("13:12:00"), "bay_expires_at": t("13:12:00")}
    assert turn(late, now=t("13:10:20")).action == "ASK"
    assert turn(late, now=t("13:10:39")).action == "ASK"
    done(turn(late, now=T), "RELEASE", "WINDOW_CLOSED")


def test_nothing_is_asked_before_the_window_opens():
    done(turn(now=OPENS - SECOND), "DEFER", "NOT_OPEN")
    assert turn(now=OPENS).action == "ASK"


@pytest.mark.parametrize("over, reason", [
    ({"expires_at": NOW}, "HOLD_EXPIRED"), ({"quote_valid_until": NOW}, "HOLD_EXPIRED"),
])
def test_an_expired_hold_or_quote_is_released(over, reason):
    done(turn(over), "RELEASE", reason)


@pytest.mark.parametrize("over, reason", [
    ({"status": "CANCELED"}, "CANCELED"), ({"status": "UNMATCHED"}, "NOT_WAITING"),
    ({"version": 3}, "RESERVATION_CHANGED"), ({"dispatch_generation": 4}, "RESERVATION_CHANGED"),
    ({"taxi_type": "DELUXE"}, "RESERVATION_CHANGED"), ({"seat_count": 3}, "RESERVATION_CHANGED"),
])
def test_a_changed_or_canceled_reservation_releases_the_hold(over, reason):
    done(turn(reservation=over), "RELEASE", reason)


def test_a_moved_time_releases_the_hold():
    later = T + 60 * SECOND
    done(turn(reservation={"scheduled_at": later}, window={"opens_at": OPENS, "closes_at": later}), "RELEASE", "RESERVATION_CHANGED")


def test_an_open_request_is_not_sent_again():
    found = turn(attempts=[tried(1, closed=False, until="13:05:10")], drivers=[driver(2)])
    assert (found.action, found.attempt_no, found.respond_by, found.shift_id) == ("KEEP", 1, t("13:05:10"), None)


def test_no_reply_closes_the_turn_and_moves_to_a_driver_not_asked_yet():
    found = turn(attempts=[tried(1, closed=False, until="13:05:00")], drivers=[driver(1), driver(2)])
    assert (found.action, found.shift_id, found.attempt_no, found.closes) == ("ASK", "sh_2", 2, 1)


def test_a_declined_driver_is_not_asked_twice():
    assert turn(attempts=[tried(1)], drivers=[driver(1), driver(2)]).shift_id == "sh_2"
    done(turn(attempts=[tried(1)]), "RELEASE", "NO_DRIVER")


def test_three_turns_are_the_most():
    done(turn(attempts=[tried(1), tried(2), tried(3)], drivers=[driver(4)]), "RELEASE", "NO_DRIVER")
    last = [tried(1), tried(2), tried(3, closed=False, until="13:05:00")]
    done(turn(attempts=last, drivers=[driver(4)]), "RELEASE", "NO_DRIVER", closes=3)


@pytest.mark.parametrize("now", [NOW, T, T + 60 * SECOND])
def test_an_accepted_request_is_never_released_here(now):
    found = turn(reservation={"status": "CONFIRMED"}, attempts=[tried(1, "ACCEPTED")], now=now)
    done(found, "HANDOFF", "ACCEPTED")


@pytest.mark.parametrize("status", ["CLOSED", "CONFIRMED", "HELD"])
def test_a_proposal_that_is_not_asking_is_left_to_its_owner(status):
    done(turn({"status": status}), "STOP", "PROPOSAL_NOT_PENDING")


@pytest.mark.parametrize("change", [
    {"hold": {"version": 2.0}}, {"hold": {"seat_count": 5}, "reservation": {"seat_count": 5}},
    {"hold": {"expires_at": None}}, {"hold": {"taxi_type": "LARGE"}, "reservation": {"taxi_type": "LARGE"}},
    {"window": {"opens_at": OPENS, "closes_at": T + SECOND}}, {"window": None}, {"now": NOW.replace(tzinfo=None)},
    {"attempts": [tried(2)]}, {"attempts": [tried(1, closed=False), tried(2, closed=False)]}, {"attempts": [{}]},
], ids=["실수 버전", "5석", "확보 기한 없음", "모르는 차종", "마감이 T가 아님", "정책 없음", "시간대 없음", "차례 누락", "열린 요청 둘", "빈 시도"])
def test_damaged_evidence_neither_asks_nor_releases(change):
    done(turn(**change), "HOLD", "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("over", [{"bay_expires_at": NOW}, {"bay_status": "RELEASED"}], ids=["칸 기한", "칸 해제"])
def test_a_lost_bay_releases_the_hold(over):
    done(turn(over), "RELEASE", "BAY_LOST")
    done(turn(over, attempts=[tried(1, closed=False, until="13:05:10")]), "RELEASE", "BAY_LOST", closes=1)


def test_the_reply_is_never_later_than_the_bay():
    assert turn({"bay_expires_at": NOW + 3 * SECOND}).respond_by == NOW + 3 * SECOND


@pytest.mark.parametrize("over, cap", [
    ({"bay_expires_at": t("13:05:03")}, "13:05:03"), ({"quote_valid_until": t("13:05:04")}, "13:05:04"),
    ({"expires_at": t("13:05:05")}, "13:05:05"),
])
def test_a_kept_request_is_capped_too(over, cap):
    found = turn(over, attempts=[tried(1, closed=False, until="13:05:10")])
    assert (found.action, found.respond_by) == ("KEEP", t(cap))


def test_a_kept_request_never_passes_the_reserved_time():
    late = {"expires_at": t("13:12:00"), "quote_valid_until": t("13:12:00"), "bay_expires_at": t("13:12:00")}
    assert turn(late, attempts=[tried(1, closed=False, until="13:11:00")], now=t("13:10:30")).respond_by == T


@pytest.mark.parametrize("attempts", [
    [tried(1, closed=False), tried(2)],
    [tried(1) | {"decision": "MAYBE"}],
    [tried(1, closed=False) | {"decision": "DECLINED"}],
    [tried(1, "ACCEPTED"), tried(2)],
], ids=["뒤 차례가 있는데 열림", "모르는 결정", "열렸는데 결정", "수락 뒤 다음 차례"])
def test_a_history_that_does_not_add_up_is_held(attempts):
    done(turn(attempts=attempts, drivers=[driver(9)]), "HOLD", "BASIS_INSUFFICIENT")


def test_a_confirmed_reservation_without_an_acceptance_is_held():
    done(turn(reservation={"status": "CONFIRMED"}), "HOLD", "TORN_RECORD")
    done(turn({"status": "CONFIRMED"}, {"status": "CONFIRMED"}, attempts=[tried(1)]), "HOLD", "TORN_RECORD")


@pytest.mark.parametrize("need_type, car_type, reason", [
    (None, "MEDIUM", None), (None, "DELUXE", "VEHICLE_INELIGIBLE"), ("DELUXE", "DELUXE", None), ("DELUXE", "MEDIUM", "VEHICLE_INELIGIBLE"),
], ids=["즉시 중형", "즉시 모범 제외", "모범 예약", "모범 예약에 중형"])
def test_only_a_reservation_asks_for_another_car_type(need_type, car_type, reason):
    need = {"proposal_id": "P-1", "seat_count": 2, "is_pool": False} | ({"taxi_type": need_type} if need_type else {})
    assert rules.check_driver(need, driver(1, taxi_type=car_type), NOW) == reason


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
@pytest.mark.parametrize("mode, scheduled, limit, now, is_due", [
    ("SOLO", "13:05:00", "13:04:30", "13:04:40", False),
    ("SOLO", "13:05:00", "13:04:30", "13:05:00", True),
    ("SOLO", "13:05:00", "13:04:20", "13:04:25", True),
    ("SOLO", None, "13:04:30", "13:04:40", True),
    ("SOLO", "13:05:00", None, "13:04:10", True),
    ("PARTY_ONLY", "13:05:00", "13:04:30", "13:04:40", True),
], ids=["분 내림 한도", "승차 시각 정각", "앞당긴 한도", "즉시", "한도 없음", "단독 아님"])
def test_only_the_floored_limit_of_a_solo_reservation_waits_for_the_scheduled_time(w, mode, scheduled, limit, now, is_due):  # noqa: F811
    """접수 12:49:30, 승차 13:05:00이면 15분 30초를 내림해 한도가 13:04:30으로 저장된다."""
    hold_alone(w)
    w.sql("update calls set mode = %s, requested_at = %s, wait_limit_at = %s, scheduled_at = %s where call_id = 'C-1042'",
          mode, w.at("12:49:30"), limit and w.at(limit), scheduled and w.at(scheduled))
    w.sql("update call_conditions set wait_limit = 15 where call_id = 'C-1042'")
    w.set(now)
    assert bool(run(w, expiry.find_due)) is is_due


@pytest.mark.parametrize("kind, car_type, is_pool", [(None, "MEDIUM", False), ("VAN", "VAN", False), ("DELUXE", "DELUXE", True)],
                         ids=["빈 차종", "모르는 차종", "동승의 모범"])
def test_an_unsupported_need_takes_no_car(kind, car_type, is_pool):
    need = {"proposal_id": "P-1", "seat_count": 2, "is_pool": is_pool, "taxi_type": kind}
    car = driver(1, taxi_type=car_type, is_pool_dispatch_enabled=True)
    assert rules.check_driver(need, car, NOW) == "VEHICLE_INELIGIBLE"


def test_a_large_car_serves_a_large_need_that_is_not_pooled():
    """일행 전용은 대형을 쓴다(#298). 외부 동승만 중형이다."""
    need = {"proposal_id": "P-1", "seat_count": 2, "is_pool": False, "taxi_type": "LARGE"}
    assert rules.check_driver(need, driver(1, taxi_type="LARGE"), NOW) is None


HELD_BAY = {"status": "HELD", "bay_id": "B-1", "seat_count": 2, "start_at": T, "end_at": T + 60 * SECOND, "expires_at": t("13:09:00")}


def current(over=None, call=None, was=None):
    """repository.load_current의 예약 제안 모양. 값은 #347 저장 합의를 따른 시험 값이다."""
    held = {"version": 2, "dispatch_generation": 3, "taxi_type": "DELUXE", "scheduled_at": T.isoformat()} | (was or {})
    now = {"call_id": "C-1", "mode": "SOLO", "status": "PROVISIONAL", "active_proposal_id": "P-1", "version": 2, "dispatch_generation": 3,
           "scheduled_at": T, "limits": {"taxi_type": "DELUXE", "headcount": 2}} | (call or {})
    return {"proposal_id": "P-1", "status": "DRIVER_PENDING", "pickup_at": T, "zone_id": "Z-1", "rep_by": None, "offers": {"C-1": {}},
            "expires_at": t("13:09:00"), "quote_until": t("13:09:30"), "attempts": [], "calls": {"C-1": now},
            "snapshot": {"seat_count": 2, "bay_id": "B-1", "stop_seconds": 60, "calls": {"C-1": held}},
            "reservation": HELD_BAY} | (over or {})


def test_a_loaded_hold_leads_to_one_request_for_the_reserved_type():
    hold, reservation, attempts = read_hold(current())
    cars = [driver(1), driver(2, taxi_type="DELUXE")]
    found = next_turn(hold, reservation, WINDOW, attempts, cars, etas(*cars), NOW)
    assert (found.action, found.shift_id, found.respond_by) == ("ASK", "sh_2", NOW + 15 * SECOND)


@pytest.mark.parametrize("call, reason", [({"version": 3}, "RESERVATION_CHANGED"),
                                          ({"limits": {"taxi_type": "MEDIUM", "headcount": 2}}, "RESERVATION_CHANGED"),
                                          ({"status": "CANCELED", "active_proposal_id": None}, "CANCELED")])
def test_a_loaded_hold_is_compared_with_what_is_stored_now(call, reason):
    hold, reservation, attempts = read_hold(current(call=call))
    assert next_turn(hold, reservation, WINDOW, attempts, [driver(1)], etas(driver(1)), NOW)[:2] == ("RELEASE", reason)


@pytest.mark.parametrize("given", [
    {"was": {"dispatch_generation": None}}, {"call": {"dispatch_generation": 4}}, {"call": {"status": "REQUESTED", "active_proposal_id": None}},
    {"call": {"active_proposal_id": "P-2"}}, {"over": {"reservation": HELD_BAY | {"bay_id": "B-2"}}},
    {"over": {"reservation": HELD_BAY | {"start_at": NOW}}}, {"over": {"reservation": HELD_BAY | {"end_at": T}}},
    {"over": {"rep_by": NOW}}, {"over": {"reservation": None}}, {"over": {"pickup_at": NOW}}, {"call": {"mode": "PARTY_ONLY"}},
    {"call": {"limits": None}}, {"was": {"scheduled_at": None}}, {"over": {"snapshot": {"seat_count": 2, "bay_id": "B-1", "stop_seconds": 60, "calls": {}}}}],
    ids=["세대 없음", "세대 불일치", "점유 해제", "다른 제안", "바뀐 칸", "칸 시작 불일치", "칸 끝 불일치", "동승", "칸 없음", "승차 시각 불일치", "일행 전용", "조건 없음",
         "예약 시각 없음", "호출 없음"])
def test_missing_or_foreign_evidence_is_not_read(given):
    assert read_hold(current(**given)) is None


@pytest.mark.parametrize("kind, error", [("MEDIUM", None), ("DELUXE", None), ("LARGE", "PARTY_INELIGIBLE"), (None, "PARTY_INELIGIBLE")])
def test_a_solo_call_is_eligible_only_for_its_two_types(kind, error):
    call = {"mode": "SOLO", "limits": {"headcount": 2, "taxi_type": kind},
            "people": [{"role": "REPRESENTATIVE", "status": "ACTIVE", "dropoff": "x"}]}
    assert rules.check_group({"C-1": call}, 2) == error


def test_a_cancel_is_still_released_when_the_bay_no_longer_matches():
    gone = current(over={"reservation": HELD_BAY | {"bay_id": "B-2"}}, call={"status": "CANCELED", "active_proposal_id": None})
    hold, reservation, attempts = read_hold(gone)
    assert next_turn(hold, reservation, WINDOW, attempts, [driver(1)], etas(driver(1)), NOW)[:2] == ("RELEASE", "CANCELED")
