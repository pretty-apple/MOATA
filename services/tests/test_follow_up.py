"""배차에 실패한 예약은 다시 예약이나 즉시 호출 하나로만 이어진다(RSV-03)."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_boarding import add, key, person
from test_call_create import connect, post, solo
from test_fare_estimates import road  # noqa: F401
from test_payment_calls import add_card
from test_reservations import NOON, at, book, cancel, me, noon  # noqa: F401


@pytest.fixture
def failed(api, me):  # noqa: F811
    """기사를 찾지 못해 끝난 예약."""
    booked = book(api, me)
    end(api, booked["call_id"])
    return booked["call_id"]


def end(api, call_id, status="UNMATCHED"):
    api.sql("update calls set status = %s where call_id = %s", status, call_id)


def call(api, who, parent, status=201, error=None, headers=None, **changes):
    body = solo(api, who, parent_call_id=parent, **changes)
    return post(api, who, body, status, error, headers)


def count_children(api, parent):
    """이어진 호출의 수와 그 호출에 카드를 붙인 참여자의 수."""
    return api.sql(
        "select count(distinct c.call_id), count(m.method_id) from calls c join"
        " party_members m using (party_id) where c.parent_call_id = %s",
        parent,
    )[0]


def count_mine(api, who):
    return api.sql(
        "select count(*) from parties join party_members using (party_id) where"
        " member_id = %s",
        who.id,
    )[0][0]


def test_call_follows_a_failed_reservation(api, me, failed):  # noqa: F811
    headers = key()
    body = solo(api, me, parent_call_id=failed)
    first = post(api, me, body, headers=headers)
    assert first["status"] == "REQUESTED" and first["reservation_id"] is None
    assert post(api, me, body, headers=headers) == first
    assert count_children(api, failed) == (1, 1)
    assert api.sql(
        "select parent_call_id, scheduled_at from calls where call_id = %s",
        first["call_id"],
    ) == [(failed, None)]


def test_late_requests_get_the_call(api, me, failed):  # noqa: F811
    first = call(api, me, failed)
    # 진행 중인 호출이 있어도, 다른 조건이나 지난 시각을 보내도 먼저 부른 것을 받는다
    late = call(api, me, failed, headcount=1, ready_at="2026-01-01T00:00:00Z")
    assert late == first
    seen = book(api, me, parent_call_id=failed, scheduled_at=at(-1))
    assert (seen["call_id"], seen["status"]) == (first["call_id"], "REQUESTED")
    assert seen["reservation_id"] is None and seen["scheduled_at"] is None
    assert seen["booking_fee_krw"] == 0
    assert (seen["origin"], seen["destination"]) == (
        first["origin"],
        first["destination"],
    )
    assert count_children(api, failed) == (1, 1) and count_mine(api, me) == 2


def test_late_requests_get_the_reservation(api, me, failed):  # noqa: F811
    first = book(api, me, parent_call_id=failed)
    assert book(api, me, parent_call_id=failed, scheduled_at=at(5)) == first
    seen = call(api, me, failed)
    assert (seen["call_id"], seen["reservation_id"], seen["headcount"]) == (
        first["call_id"],
        first["reservation_id"],
        2,
    )
    assert count_children(api, failed) == (1, 1) and count_mine(api, me) == 2


def test_late_requests_get_the_current_status(api, me, failed):  # noqa: F811
    first = call(api, me, failed)
    end(api, first["call_id"], "CANCELED")
    assert call(api, me, failed)["status"] == "CANCELED"
    assert book(api, me, parent_call_id=failed)["status"] == "CANCELED"
    assert count_children(api, failed) == (1, 1)


def test_failed_follow_up_reservation_can_be_followed(api, me, failed):  # noqa: F811
    again = book(api, me, parent_call_id=failed)
    end(api, again["call_id"])
    last = call(api, me, again["call_id"])
    assert (
        count_children(api, failed) == count_children(api, again["call_id"]) == (1, 1)
    )
    assert last["call_id"] not in (failed, again["call_id"])


@pytest.mark.parametrize("kinds", ["CCCC", "RRRR", "CRCR", "RCRC"])
def test_requests_at_the_same_time(api, me, failed, kinds):  # noqa: F811
    """모두 후속이 없는 것을 확인하고 회원 줄을 기다리게 한 뒤 한꺼번에 보낸다."""
    jobs = {
        "C": lambda: call(api, me, failed),
        "R": lambda: book(api, me, parent_call_id=failed),
    }
    with ThreadPoolExecutor(len(kinds)) as pool, connect(api) as other:
        other.execute("select 1 from members where member_id = %s for update", (me.id,))
        asked = [pool.submit(jobs[kind]) for kind in kinds]
        until = time.monotonic() + 10
        while api.sql(
            "select count(*) from pg_stat_activity where datname = current_database()"
            " and cardinality(pg_blocking_pids(pid)) > 0"
        ) != [(len(kinds),)]:
            assert time.monotonic() < until, "모두 회원 줄을 기다려야 한다"
            time.sleep(0.01)
        other.commit()
        replies = [a.result(timeout=20) for a in asked]
    assert len({r["call_id"] for r in replies}) == 1
    assert count_children(api, failed) == (1, 1) and count_mine(api, me) == 2


@pytest.mark.parametrize("send", [call, book])
def test_member_suspended_while_waiting_gets_nothing(api, me, failed, send):  # noqa: F811
    """회원 줄을 기다리는 동안 다른 신청이 후속을 만들고 회원이 정지됐다."""
    late = call(api, me, failed)["call_id"]
    api.sql("update calls set parent_call_id = null where call_id = %s", late)
    want = {"status": 401, "error": "UNAUTHORIZED"}
    args = (failed,) if send is call else ()
    want |= {} if send is call else {"parent_call_id": failed}
    with ThreadPoolExecutor(1) as pool, connect(api) as other:
        other.execute("select 1 from members where member_id = %s for update", (me.id,))
        asked = pool.submit(send, api, me, *args, **want)
        until = time.monotonic() + 10
        while not api.sql(
            "select 1 from pg_stat_activity where datname = current_database() and"
            " cardinality(pg_blocking_pids(pid)) > 0"
        ):
            assert time.monotonic() < until, "회원 줄을 기다려야 한다"
            time.sleep(0.01)
        other.execute(
            "update calls set parent_call_id = %s where call_id = %s", (failed, late)
        )
        other.execute(
            "update members set status = 'SUSPENDED' where member_id = %s", (me.id,)
        )
        other.commit()
        asked.result(timeout=20)


def test_failure_leaves_nothing_and_can_be_tried_again(api, me, failed):  # noqa: F811
    others, headers = add_card(api, person(api, "customer").id), key()
    missing = "PAYMENT_METHOD_NOT_FOUND"
    call(api, me, failed, 404, missing, headers, method_id=others)
    book(api, me, 404, missing, parent_call_id=failed, method_id=others)
    assert count_children(api, failed) == (0, 0) and count_mine(api, me) == 1
    call(api, me, failed, headers=headers)
    assert count_children(api, failed) == (1, 1)


def test_only_my_failed_reservation(api, me, failed):  # noqa: F811
    first = call(api, me, failed)
    stranger = person(api, "customer")
    stranger.card = add_card(api, stranger.id)
    call(api, stranger, failed, 400, "INVALID_REQUEST")
    book(api, stranger, 400, "INVALID_REQUEST", parent_call_id=failed)
    call(api, stranger, "call_none", 400, "INVALID_REQUEST")
    end(api, first["call_id"])  # 실패했지만 예약이 아니었던 호출
    call(api, me, first["call_id"], 400, "INVALID_REQUEST")
    waiting = book(api, me)
    call(api, me, waiting["call_id"], 400, "INVALID_REQUEST")
    cancel(api, me, waiting, 0)  # 직접 취소한 예약은 다시 예약만 된다
    call(api, me, waiting["call_id"], 400, "INVALID_REQUEST")
    book(api, me, parent_call_id=waiting["call_id"])
    assert count_mine(api, stranger) == 0


def test_only_solo_calls_follow(api, me, failed):  # noqa: F811
    changes = {"mode": "EXTERNAL_POOL", "gender_rule": "SAME_GENDER", "headcount": 1}
    call(api, me, failed, 422, "INVALID_CALL_CONDITION", **changes)
    assert count_children(api, failed) == (0, 0)


def test_restricted_member_cannot_start_a_follow_up(api, me, failed):  # noqa: F811
    add(
        api,
        "sanctions",
        member_id=me.id,
        source_type="AUTO",
        action="CALL_LIMIT",
        reason="반복 미탑승",
        status="ACTIVE",
        starts_at=NOON.replace(hour=0),
    )
    call(api, me, failed, 403, "CALL_RESTRICTED")
    book(api, me, 403, "CALL_RESTRICTED", parent_call_id=failed)
    assert count_children(api, failed) == (0, 0)


def test_failed_reservation_costs_nothing(api, me, failed):  # noqa: F811
    before = api.sql("select count(*) from orders")
    call(api, me, failed)
    assert api.sql("select count(*) from orders") == before
    assert api.sql("select status from calls where call_id = %s", failed) == [
        ("UNMATCHED",)
    ]


def test_ordinary_call_answer_is_unchanged(api, me):  # noqa: F811
    assert "reservation_id" not in post(api, me, solo(api, me))
