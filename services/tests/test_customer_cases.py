from concurrent.futures import ThreadPoolExecutor
from itertools import count

import pytest
from test_boarding import add, key, person, ride  # noqa: F401
from test_drivers import operator  # noqa: F401

numbers = count(400000)
CASES = "/customer/cases"


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


def ask(api, who, status=201, error=None, headers=None, **body):
    return api(
        "POST",
        CASES,
        who.token,
        status,
        error,
        headers=headers or key(),
        json={"category": "FARE", "body": "요금이 궁금합니다.", **body},
    )


def lose(api, who, trip, status=201, error=None, headers=None, **body):
    return api(
        "POST",
        f"/customer/trips/{trip}/lost-items",
        who.token,
        status,
        error,
        headers=headers or key(),
        json={"item_name": "검은 우산", **body},
    )


def ridden(api, x, who, status="ALIGHTED"):
    api.sql(
        "update trip_passengers set status = %s where ride_id = %s", status, who.ride
    )


def test_inquiry_is_saved_once(api):
    me, headers = person(api, "customer"), key()
    case = ask(api, me, headers=headers)
    assert set(case) == {"case_id", "case_no", "category", "status", "created_at"}
    assert case["case_no"].startswith("Q-") and case["status"] == "RECEIVED"
    assert ask(api, me, headers=headers) == case
    ask(api, me, 409, "IDEMPOTENCY_KEY_REUSED", headers, body="다른 내용")
    assert api("GET", CASES, me.token)["total_count"] == 1


def test_body_is_required(api):
    me = person(api, "customer")
    for empty in ("", "  ", None):
        ask(api, me, 400, "CASE_BODY_REQUIRED", body=empty)
    ask(api, me, 400, "INVALID_REQUEST", category="DOUBLE_PAYMENT")
    ask(api, me, 400, "INVALID_REQUEST", body="가" * 2001)


def test_report_needs_my_trip(api, ride):  # noqa: F811
    x = ride()
    me, stranger = x.people[0], person(api, "customer")
    report = {"category": "VEHICLE_MISMATCH", "reported_plate_number": "서울 33바 1"}
    ask(api, me, 400, "INVALID_REQUEST", **report)
    # 번호판이 달라 타지 않았어도 배정된 운행이면 신고할 수 있다
    case = ask(api, me, trip_id=x.trip.id, **report)
    assert case["case_no"].startswith("S-")
    assert api.sql(
        "select kind, plate_reported, trip_id, ride_id from cases join case_links using"
        " (case_id) where case_id = %s",
        case["case_id"],
    ) == [("REPORT", "서울 33바 1", x.trip.id, me.ride)]
    for trip in (x.trip.id, "trip_none"):
        ask(api, stranger, 403, "NOT_TRIP_PASSENGER", trip_id=trip, **report)
    wrong = {"category": "FARE", "reported_plate_number": "서울 33바 1"}
    ask(api, me, 400, "INVALID_REQUEST", **wrong)


def test_list_is_mine_and_newest_first(api, ride):  # noqa: F811
    x = ride()
    me = x.people[0]
    ridden(api, x, me)
    ask(api, person(api, "customer"))
    first, second = ask(api, me), ask(api, me, category="POOL")
    lost = lose(api, me, x.trip.id)
    api.sql(
        "update cases set status = 'RESOLVED' where case_id = %s", first["case_id"]
    )
    page = api("GET", CASES, me.token, params={"size": 2})
    assert page["total_count"] == 3
    assert [c["case_id"] for c in page["items"]] == [lost["case_id"], second["case_id"]]
    done = api("GET", CASES, me.token, params={"status": "RESOLVED"})["items"]
    assert [c["case_id"] for c in done] == [first["case_id"]]
    api("GET", CASES, me.token, 400, "INVALID_REQUEST", params={"status": "OPEN"})


def test_detail_shows_sent_replies_but_no_notes(api, ride, operator):  # noqa: F811
    x = ride()
    me = x.people[0]
    case = ask(api, me, trip_id=x.trip.id)
    case_id, path = case["case_id"], f"{CASES}/{case['case_id']}"
    assert api("GET", path, me.token) == {
        **case,
        "body": "요금이 궁금합니다.",
        "trip_id": x.trip.id,
        "replies": [],
        "result_summary": None,
    }
    operator()
    who = api.sql("select operator_id from operators limit 1")[0][0]
    add(
        api,
        "case_events",
        case_id=case_id,
        operator_id=who,
        type="NOTE",
        note="내부 메모",
    )
    add(
        api,
        "case_events",
        case_id=case_id,
        operator_id=who,
        type="RESOLVE",
        evidence="내부 근거",
        result="환불했습니다.",
    )
    for status, sent_at in (("SENT", "2026-12-24T10:00:00Z"), ("QUEUED", None)):
        add(
            api,
            "replies",
            case_id=case_id,
            operator_id=who,
            body=f"답변 {status}",
            status=status,
            sent_at=sent_at,
        )
    seen = api("GET", path, me.token)
    assert [r["body"] for r in seen["replies"]] == ["답변 SENT"]
    assert seen["result_summary"] is None  # 다시 연 문의는 아직 결과가 없다
    api.sql("update cases set status = 'RESOLVED' where case_id = %s", case_id)
    seen = api("GET", path, me.token)
    assert seen["result_summary"] == "환불했습니다." and "내부" not in str(seen)


def test_detail_is_for_the_owner(api):
    case = ask(api, person(api, "customer"))
    other = person(api, "customer").token
    api("GET", f"{CASES}/{case['case_id']}", other, 403, "NOT_CASE_OWNER")
    api("GET", f"{CASES}/case_none", other, 404, "CASE_NOT_FOUND")
    driver = person(api, "driver").token
    api("GET", f"{CASES}/{case['case_id']}", driver, 401, "UNAUTHORIZED")


def test_lost_item_is_saved_with_a_case(api, ride):  # noqa: F811
    x, headers = ride(), key()
    me = x.people[0]
    ridden(api, x, me)
    detail = {
        "features": "손잡이가 나무",
        "lost_location": "뒷자리",
        "lost_at": "2026-12-24T13:00:00Z",
    }
    lost = lose(api, me, x.trip.id, headers=headers, **detail)
    assert set(lost) == {"case_id", "case_no", "status", "received_at"}
    assert lost["case_no"].startswith("L-") and lost["status"] == "RECEIVED"
    assert lose(api, me, x.trip.id, headers=headers, **detail) == lost
    assert api.sql(
        "select trip_id, kind, item_name, features, location, status from lost_items"
        " where case_id = %s",
        lost["case_id"],
    ) == [(x.trip.id, "LOST", "검은 우산", "손잡이가 나무", "뒷자리", "UNMATCHED")]
    seen = api("GET", f"{CASES}/{lost['case_id']}", me.token)
    assert (seen["trip_id"], seen["category"]) == (x.trip.id, "LOST_ITEM")


def test_lost_item_is_refused(api, ride):  # noqa: F811
    x = ride()
    me, friend = x.people
    ridden(api, x, me)
    lose(api, me, x.trip.id, 400, "ITEM_NAME_REQUIRED", item_name=" ")
    lose(api, me, "trip_none", 404, "TRIP_NOT_FOUND")
    lose(api, friend, x.trip.id, 403, "NOT_TRIP_PASSENGER")  # 아직 타지 않았다
    lose(api, person(api, "customer"), x.trip.id, 403, "NOT_TRIP_PASSENGER")
    assert api.sql("select count(*) from lost_items where trip_id = %s", x.trip.id) == [
        (0,)
    ]


def test_double_click_makes_one_case(api):
    me, headers = person(api, "customer"), key()
    with ThreadPoolExecutor(4) as pool:
        cases = list(pool.map(lambda _: ask(api, me, headers=headers), range(4)))
    assert len({c["case_id"] for c in cases}) == 1
