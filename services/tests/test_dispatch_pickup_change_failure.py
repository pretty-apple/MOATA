import os
import uuid

import pytest
from test_dispatch_customer_api import ask, client, decision, post  # noqa: F401
from test_dispatch_pickup_change import answer, close_zone, drive, make_dearer, proposed, ride, sweep  # noqa: F401
from test_dispatch_pipeline import connect, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
NOTHING = ("NONE", [])
FAILED = ("PICKUP_CHANGE_FAILED", ["FREE_CANCEL"])


def read(ride, person="P2", call="C-1042"):  # noqa: F811
    return ask(ride.client, ride.w, person, "GET", f"/calls/{call}/recovery-options")


def seen(ride, *who):  # noqa: F811
    shown = read(ride, *who)
    return shown["situation"], shown["options"]


def choose(ride, shown, choice="FREE_CANCEL", person="P2", call="C-1042", status=200, error=None, key=None):  # noqa: F811
    return post(ride.client, ride.w, person, f"/calls/{call}/recovery-decisions", decision(shown, choice), status, error, key)


def fail(ride, how="driver"):  # noqa: F811
    make_dearer(ride)
    proposal, _ = proposed(ride)
    if how == "driver":
        drive(ride, proposal, "DECLINED")
    elif how == "rep":
        answer(ride, "P2", proposal, "DECLINED")
    else:
        ride.w.sql("update proposals set expires_at = clock_timestamp() where proposal_id = %s", proposal)
        sweep(ride)


@pytest.mark.parametrize("how", ["driver", "rep", "time"])
def test_a_failed_change_opens_a_free_cancel(ride, how):  # noqa: F811
    assert seen(ride) == NOTHING
    fail(ride, how)
    assert seen(ride) == seen(ride, "P3", "C-1043") == FAILED
    assert seen(ride, "P1") == ("PICKUP_CHANGE_FAILED", [])  # 대표가 아니면 상황만 본다


def test_nothing_opens_while_the_change_can_still_be_accepted(ride):  # noqa: F811
    proposed(ride)
    assert seen(ride) == NOTHING


def test_a_lifted_control_closes_the_choice(ride):  # noqa: F811
    fail(ride)
    shown = read(ride)
    ride.w.sql("update zone_controls set status = 'CANCELED'")
    assert seen(ride) == NOTHING
    choose(ride, shown, status=409, error="RECOVERY_OPTION_UNAVAILABLE")


def test_the_free_cancel_is_done_once_and_keeps_the_other_party(ride):  # noqa: F811
    fail(ride)
    shown, key = read(ride), uuid.uuid4()
    choose(ride, {**shown, "state_version": shown["state_version"] + 1}, status=409, error="STATE_VERSION_CONFLICT")
    choose(ride, shown, person="P1", status=403, error="NOT_CALL_REPRESENTATIVE")
    done = choose(ride, shown, key=key)
    assert done["call_status"] == "CANCELED" and choose(ride, shown, key=key) == done
    assert ride.w.count("trip_events", "event_type = 'PICKUP_CHANGE_FAILED' and reason = 'C-1042'") == 1
    assert ride.w.one("select detail from call_events where call_id = 'C-1042' and after_status = 'CANCELED'") == "PICKUP_CHANGE_FAILED"
    assert ride.w.one("select status from calls where call_id = 'C-1043'") == "CONFIRMED" and ride.w.count("trips", "status = 'ASSIGNED'") == 1


@pytest.mark.parametrize("is_free", [True, False])
def test_only_the_free_cancel_is_left_out_of_the_count(ride, is_free):  # noqa: F811
    fail(ride)
    path = "/calls/C-1042/cancellation-estimate"
    if is_free:  # 먼저 남은 인원으로 가겠다고 한 기록이 있어도 세지 않는다
        ride.w.add("trip_events", trip_id=ride.trip, event_type="DEPART_WITH_REMAINING", reason="C-1042", actor="CUSTOMER")
        choose(ride, read(ride))
    else:
        found = ask(ride.client, ride.w, "P2", "GET", path)
        post(ride.client, ride.w, "P2", "/calls/C-1042/cancellations",
             {"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": found["fee_krw"], "trip_id": found["trip_id"]})
    ride.w.call("C-new", "PA-new", ride.w.at("13:05:00"), None, [("P2-new", 0)], members={"P2-new": ride.w.member("P2")})
    assert ask(ride.client, ride.w, "P2", "GET", path.replace("C-1042", "C-new"))["today_cancel_count"] == int(not is_free)


def test_the_party_still_waiting_is_offered_when_another_boarded(ride):  # noqa: F811
    ride.w.sql("update trip_passengers set status = 'BOARDED', boarded_at = clock_timestamp() where participant_id = 'P3'")
    close_zone(ride)
    assert seen(ride) == FAILED and seen(ride, "P3", "C-1043") == NOTHING


def test_a_party_that_partly_boarded_is_not_split(ride):  # noqa: F811
    ride.w.sql("update trip_passengers set status = 'BOARDED', boarded_at = clock_timestamp() where participant_id = 'P1'")
    close_zone(ride)
    assert seen(ride) == NOTHING


def test_departing_with_the_remaining_is_not_offered_from_a_closed_place(ride):  # noqa: F811
    """승차장을 못 바꾼 뒤 상대가 취소해도 통제된 곳에서 출발을 고를 수 없다."""
    fail(ride)
    choose(ride, read(ride))
    shown = read(ride, "P3", "C-1043")
    assert (shown["situation"], shown["options"]) == FAILED
    choose(ride, shown, "DEPART_WITH_REMAINING", "P3", "C-1043", 409, "RECOVERY_OPTION_UNAVAILABLE")
    choose(ride, shown, person="P3", call="C-1043")
    assert ride.w.count("trips", "status = 'ASSIGNED'") == 0


@pytest.mark.parametrize("is_swept", [False, True])
def test_the_one_left_behind_while_answering_is_offered(ride, is_swept):  # noqa: F811
    """답하는 사이 상대가 취소하면 변경안은 확정될 수 없다. 정리되기 전에도 통제된 곳에서 출발을 고르게 하지 않는다."""
    proposed(ride)
    fee = ask(ride.client, ride.w, "P2", "GET", "/calls/C-1042/cancellation-estimate")["fee_krw"]
    post(ride.client, ride.w, "P2", "/calls/C-1042/cancellations", {"reason": "CHANGE_OF_PLAN", "trip_id": ride.trip, "confirmed_fee_krw": fee})
    if is_swept:
        sweep(ride)
        assert ride.w.sql("select close_reason from proposals where kind = 'CHANGE'") == [("CALL_CANCELED",)]
    assert seen(ride, "P3", "C-1043") == FAILED
    choose(ride, read(ride, "P3", "C-1043"), person="P3", call="C-1043")


def test_a_failure_of_a_lifted_control_does_not_count_for_another(ride):  # noqa: F811
    fail(ride)
    ride.w.sql("update zone_controls set status = 'CANCELED'")
    close_zone(ride)
    assert seen(ride) == NOTHING
    sweep(ride)  # 새 통제의 변경안이 답을 기다린다
    assert seen(ride) == NOTHING
    drive(ride, ride.w.one("select proposal_id from proposals where kind = 'CHANGE' and status = 'HELD'"), "DECLINED")
    assert seen(ride) == FAILED
