"""전원이 동의한 제안을 기사 한 명씩 차례로 묻는 흐름: 인계 → 첫 요청 → 거절·시간 초과 → 다음 기사. 실제 Postgres가 있어야 돈다 (DATABASE_URL).

여기서는 요청 회차와 확보가 어긋나지 않는지까지 본다. 수락과 운행 생성은 test_dispatch_confirm.py에 있다.
"""
import os
import uuid

import pytest
from test_dispatch_proposal import (  # noqa: F401
    close,
    detail,
    handoffs,
    leave_by,
    linked,
    reply,
    state,
    to_agreed,
    to_proposed,
)
from test_dispatch_store import (  # noqa: F401
    BOTH,
    dsn,
    hold_alone,
    race,
    run,
    settle,
    w,
)

from core.http import ApiError
from dispatch import repository as repo
from dispatch import service, supply
from dispatch.matching_port import DispatchPort
from matching import proposals, repository
from payments.calls import prepare_payment

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
UNSENT = "update dispatch_events set notified_at = null where kind = 'DRIVER_SEARCH_REQUESTED'"


def consume(w, supply=None, step=False, pid=None):  # noqa: F811
    def go(c):
        return proposals.consume_next(c, pid, supply=supply or w.supply())
    return go if step else run(w, go)


def ask(w, last_no, supply=None, step=False):  # noqa: F811
    pid = w.pid()

    def go(c):
        return service.open_attempt(c, pid, 1, last_no, supply or w.supply())
    return go if step else run(w, go)


def answer(w, vehicle, no=1, decision="ACCEPTED", version=1, key=None, step=False, supply=None, started=None):  # noqa: F811
    pid, key = w.pid(), key or uuid.uuid4()
    body = {"version": version, "attempt_no": no, "decision": decision, "decline_reason": None if decision == "ACCEPTED" else "UNAVAILABLE"}

    def go(c):
        return service.reply_driver(c, f"D-{vehicle}", pid, body, key, str(body), supply or w.supply(), started)
    return go if step else run(w, go)


def decline(w, vehicle, no=1, version=1, step=False):  # noqa: F811
    return answer(w, vehicle, no, "REJECTED", version, step=step)


def agree(w):  # noqa: F811
    to_agreed(w)
    w.seen("V1", "13:04:25")
    w.set("13:04:26")


def to_requested(w):  # noqa: F811
    agree(w)
    assert consume(w) == w.pid()


def cars(w, *vehicles, seen="13:04:25"):  # noqa: F811
    """승차 지점에서 V1 다음으로 기다리는 차. 준 순서대로 왔다."""
    for n, vehicle in enumerate(vehicles, 1):
        w.driver(vehicle, zone="B", phase="WAITING", arrived=f"13:0{n}:00", seen=seen)


def attempts(w):  # noqa: F811
    return w.sql("select attempt_no, driver_id, decision, close_reason from driver_requests where proposal_id = %s order by attempt_no", w.pid())


def assert_released(w):  # noqa: F811
    assert w.count("reservations", "status = 'HELD'") == w.count("dispatch_member_holds") == w.count("calls", "active_proposal_id is not null") == 0
    assert w.count("driver_requests", "closed_at is null") == w.count("trips") == 0
    released = "select count(*) from call_events where after_status = 'REQUESTED' and call_id = 'C-1042'"
    assert w.one(released) == 1


# --- 인계

def test_first_request_and_the_hand_over_are_saved_together(w):  # noqa: F811
    agree(w)
    assert ask(w, 0)["error"] == "NOT_HANDED_OVER" and w.count("driver_requests") == 0  # 동승의 첫 요청은 인계로만 연다
    assert consume(w) == w.pid() and consume(w) is None
    assert handoffs(w) == [(1, False)] and attempts(w) == [(1, "D-V1", None, None)]
    assert w.sql("select requested_at, expires_at from driver_requests") == [(w.at("13:04:26"), w.at("13:04:41"))]
    assert state(w) == ("DRIVER_PENDING", None) and w.statuses() == {"C-1042": "PROVISIONAL", "C-1043": "PROVISIONAL"}
    assert w.sql("select version, state_version from calls") == [(1, 4)] * 2 and len(w.events("dispatch.searching")) == 2
    (_, kind, shift, version, seen), = w.events("dispatch.requested")
    assert (kind, shift, version) == ("SHIFT", "S-V1", w.one("select state_version from shifts where shift_id = 'S-V1'"))
    assert (seen["attempt_no"], seen["respond_by"], seen["passenger_count"], seen["pickup"]["bay_id"]) == (1, w.z("13:04:41"), 3, "B-3")
    assert not any(address in str(seen) for address, in w.sql("select dropoff_address from party_members"))  # 하차지는 동까지만 보인다


def test_driver_sees_only_the_district_and_town(w):  # noqa: F811
    cars(w, "V2")
    w.sql("update party_members set dropoff_address = '서울 강남구 역삼동 123-4 모아아파트 101동'")
    to_requested(w)
    decline(w, "V1")
    ask(w, 1)
    shown = [e[4]["dropoff_areas"] for e in w.events("dispatch.requested")]
    assert len(shown) == 2 and {area for areas in shown for area in areas} == {"강남구 역삼동"}


def test_unknown_supply_keeps_the_work_for_later(w):  # noqa: F811
    agree(w)
    before = w.events()
    assert consume(w, w.supply(cost=None)) is None
    assert run(w, lambda c: proposals.consume_next(c)) is None  # 도착 시각을 아예 조회하지 못한 때
    assert state(w) == ("DRIVER_PENDING", None) and handoffs(w) == [(1, True)] and w.count("driver_requests") == 0 and w.events() == before
    assert consume(w) == w.pid() and handoffs(w) == [(1, False)]


def test_car_with_an_unknown_arrival_is_not_counted_as_no_car(w):  # noqa: F811
    agree(w)
    w.sql("update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null where shift_id = 'S-V1'")
    assert consume(w) is None and handoffs(w) == [(1, True)] and state(w) == ("DRIVER_PENDING", None)
    assert consume(w, w.supply({("V1", "B"): "TIMEOUT"})) is None and handoffs(w) == [(1, True)]
    assert consume(w, w.supply({("V1", "B"): "13:09:00"})) == w.pid() and attempts(w) == [(1, "D-V1", None, None)]


def test_car_without_a_route_closes_the_proposal(w):  # noqa: F811
    agree(w)
    w.sql("update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null where shift_id = 'S-V1'")
    assert consume(w, w.supply({("V1", "B"): "NO_ROUTE"})) is None
    assert state(w) == ("CLOSED", "NO_DRIVER") and handoffs(w) == [(1, False)]
    assert_released(w)


def test_postponed_work_does_not_block_the_next(w, monkeypatch):  # noqa: F811
    cars(w, "V2", seen="13:04:00")
    other = w.another("-two", bay="B-4")
    for one in (w, other):
        to_proposed(one)
    for one in (w, other):
        reply(one, "P2")
        reply(one, "P3")
    request, first = DispatchPort.request_driver, w.pid()

    async def postpone_first(self, conn, proposal_id, version, *, supply):
        if proposal_id == first:
            raise proposals.HandoffDeferred("ETA_UNKNOWN")
        await request(self, conn, proposal_id, version, supply=supply)
    monkeypatch.setattr(DispatchPort, "request_driver", postpone_first)
    assert consume(w) == other.pid() and (handoffs(w), handoffs(other)) == ([(1, True)], [(1, False)])


def test_two_groups_never_ask_the_same_car(w):  # noqa: F811
    cars(w, "V2", seen="13:04:00")
    other = w.another("-two", bay="B-4")
    for one in (w, other):
        to_proposed(one)
    for one in (w, other):
        reply(one, "P2")
        reply(one, "P3")
    assert {consume(w), consume(w)} == {w.pid(), other.pid()}
    assert w.count("driver_requests") == w.one("select count(distinct vehicle_id) from driver_requests") == 2


@pytest.mark.parametrize("name", ["complete_handoff", "note"])
def test_crash_before_the_hand_over_is_marked(w, monkeypatch, name):  # noqa: F811
    agree(w)
    before = w.events()

    async def crash(*args, **kwargs):
        raise RuntimeError
    with monkeypatch.context() as patch:
        patch.setattr(repository if name == "complete_handoff" else repo, name, crash)
        with pytest.raises(RuntimeError):
            consume(w)
    assert w.count("driver_requests") == 0 and handoffs(w) == [(1, True)] and w.events() == before
    assert consume(w) == w.pid() and w.count("driver_requests") == 1


def test_two_workers_hand_over_once(w):  # noqa: F811
    agree(w)
    done = run(w, consume(w, step=True), consume(w, step=True))
    assert not [d for d in done if isinstance(d, Exception)], done
    consume(w)  # 둘 다 비켜 갔으면 다음 차례가 넘긴다
    assert w.count("driver_requests") == 1 and handoffs(w) == [(1, False)] and len(w.events("dispatch.requested")) == 1


def test_no_car_closes_without_blaming_the_pair(w):  # noqa: F811
    agree(w)
    w.sql("update shifts set offline_at = %s, duty_status = 'OFFLINE'", w.at("13:04:26"))
    assert consume(w) is None and consume(w) is None
    assert state(w) == ("CLOSED", "NO_DRIVER") and detail(w) == ["NO_DRIVER"] and w.statuses() == BOTH
    assert w.count("dispatch_exclusions") == w.count("driver_requests") == 0 and handoffs(w) == [(1, False)]
    closed = [e for e in w.events("proposal.updated") if e[4]["status"] == "CLOSED"]
    assert [e[4]["close_reason"] for e in closed] == ["NO_DRIVER"] * 2 and w.events("dispatch.failed") == []  # 매칭이 한 번만 알린다
    assert_released(w)


def test_changed_route_cost_closes_the_proposal(w):  # noqa: F811
    agree(w)
    assert consume(w, w.supply(cost="MAP-3")) is None
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and detail(w) == ["COST_CHANGED"] and w.count("driver_requests") == 0
    assert_released(w)


# --- 다음 기사

def test_decline_then_timeout_then_the_third(w):  # noqa: F811
    cars(w, "V2", "V4")
    to_requested(w)
    assert decline(w, "V1")["data"] == {"attempt_no": 1, "attempt_status": "DECLINED", "proposal_status": "DRIVER_PENDING", "retry_pending": True}
    assert w.count("reservations", "status = 'HELD'") == 1 and w.count("driver_requests", "closed_at is null") == 0
    assert ask(w, 1)["data"]["attempt_no"] == 2
    w.set("13:04:41")
    assert ask(w, 2)["data"]["attempt_no"] == 3
    assert attempts(w) == [(1, "D-V1", "DECLINED", "DECLINED"), (2, "D-V2", None, "TIMEOUT"), (3, "D-V4", None, None)]
    assert decline(w, "V2", 2)["error"] == "ATTEMPT_EXPIRED" and len(attempts(w)) == 3
    assert [e[4]["reason"] for e in w.events("dispatch.request_closed")] == ["DECLINED", "TIMEOUT"]


@pytest.mark.parametrize("last", ["거절", "시간 초과"])
def test_three_drivers_at_most(w, last):  # noqa: F811
    cars(w, "V2", "V4", "V5")
    to_requested(w)
    for no, vehicle in enumerate(("V1", "V2"), 1):
        decline(w, vehicle, no)
        assert ask(w, no)["data"]["attempt_no"] == no + 1
    if last == "거절":
        assert decline(w, "V4", 3)["data"]["retry_pending"] is False
    else:
        w.set("13:04:41")
    done = ask(w, 3)
    assert (done["error"], done["data"]["close_reason"]) == ("PROPOSAL_CLOSED", "NO_DRIVER") and len(attempts(w)) == 3
    assert ask(w, 3)["error"] == "PROPOSAL_CLOSED" and len(w.events("dispatch.failed")) == 2 and w.count("dispatch_exclusions") == 0
    assert_released(w)


def test_same_driver_is_not_asked_again(w):  # noqa: F811
    to_requested(w)
    decline(w, "V1")
    assert ask(w, 1)["data"]["close_reason"] == "NO_DRIVER" and len(attempts(w)) == 1
    assert_released(w)


def test_two_workers_open_the_next_once(w):  # noqa: F811
    cars(w, "V2", "V4")
    to_requested(w)
    decline(w, "V1")
    done = race(w, ask(w, 1, step=True), ask(w, 1, step=True))
    assert [d["outcome"] for d in done] == ["APPLIED", "REPLAY"] and done[0]["data"] == done[1]["data"]
    assert [a[1] for a in attempts(w)] == ["D-V1", "D-V2"]


@pytest.mark.parametrize("is_reply_first", [True, False], ids=["거절 먼저", "정리 먼저"])
def test_decline_and_timeout_at_once_leave_one_result(w, is_reply_first):  # noqa: F811
    """응답 마감이 되는 순간 거절과 정리와 다음 요청이 겹쳤다. 정각의 거절은 시간 초과다."""
    cars(w, "V2")
    to_requested(w)
    steps = [decline(w, "V1", step=True), ask(w, 1, step=True)]
    done = race(w, *(steps if is_reply_first else steps[::-1]), meanwhile=lambda: w.set("13:04:41"))
    assert not [d for d in done if d is None or isinstance(d, Exception)], done
    assert attempts(w)[0] == (1, "D-V1", None, "TIMEOUT") and w.count("driver_requests", "closed_at is null") <= 1
    ask(w, 1)
    assert [a[1] for a in attempts(w)] == ["D-V1", "D-V2"] and len(w.events("dispatch.request_closed")) == 1


def test_unknown_supply_keeps_the_next_turn(w):  # noqa: F811
    cars(w, "V2")
    to_requested(w)
    decline(w, "V1")
    assert ask(w, 1, w.supply(cost=None)) == {"outcome": "DEFERRED", "data": None, "error": "ROUTE_COST_UNKNOWN"}
    assert state(w) == ("DRIVER_PENDING", None) and len(attempts(w)) == 1
    assert ask(w, 1)["data"]["attempt_no"] == 2


def test_car_of_a_late_request_is_waited_for(w):  # noqa: F811
    """다른 조의 요청이 시간을 넘겼지만 아직 닫히지 않았다. 정리하면 풀릴 차라 기사가 없다고 끝내지 않는다."""
    other = w.another("-two", bay="B-4")
    cars(w, "V2", seen="13:04:00")
    for one in (w, other):
        to_proposed(one)
    for one in (w, other):
        reply(one, "P2")
        reply(one, "P3")
    w.set("13:04:10")
    assert consume(w, pid=other.pid()) == other.pid()
    w.sql("update shifts set offline_at = %s, duty_status = 'OFFLINE' where shift_id not in (select shift_id from driver_requests)", w.at("13:04:10"))
    w.set("13:04:25")
    assert consume(w, pid=w.pid()) is None and handoffs(w) == [(1, True)] and state(w) == ("DRIVER_PENDING", None)


def spend(w, monkeypatch, clock):  # noqa: F811
    """기사를 고른 뒤 요청을 저장하기 직전에 시간이 clock까지 간다."""
    save = service._save_attempt

    async def slow(*args):
        w.set(clock)
        return await save(*args)
    monkeypatch.setattr(service, "_save_attempt", slow)


def test_reply_time_starts_when_the_request_is_saved(w, monkeypatch):  # noqa: F811
    agree(w)
    spend(w, monkeypatch, "13:04:41")
    assert consume(w) == w.pid()
    assert w.sql("select requested_at, expires_at from driver_requests") == [(w.at("13:04:41"), w.at("13:04:56"))]
    assert [e[4]["respond_by"] for e in w.events("dispatch.requested")] == [w.z("13:04:56")]


@pytest.mark.parametrize("no", [1, 2])
@pytest.mark.parametrize("is_expired", [True, False], ids=["전체 마감", "도보"])
def test_nothing_is_asked_when_it_became_too_late_while_choosing(w, monkeypatch, no, is_expired):  # noqa: F811
    cars(w, "V2")
    agree(w)
    if is_expired:
        w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at("13:04:27"))
    else:
        leave_by(w, "13:04:26")
    if no == 2:
        assert consume(w) == w.pid()
        decline(w, "V1")
    spend(w, monkeypatch, "13:04:27")
    if no == 1:
        assert consume(w) is None and handoffs(w) == [(1, False)]
    else:
        assert ask(w, 1)["error"] == "RECHECK_FAILED"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and len(attempts(w)) == len(w.events("dispatch.requested")) == no - 1
    assert w.count("reservations", "status = 'HELD'") == w.count("dispatch_member_holds") == 0


def test_car_that_went_stale_while_saving_is_not_asked(w, monkeypatch):  # noqa: F811
    agree(w)
    before = w.events()
    with monkeypatch.context() as patch:
        spend(w, patch, "13:04:56")  # 위치를 받은 지 30초가 넘었다
        assert consume(w) is None
    assert w.count("driver_requests") == 0 and handoffs(w) == [(1, True)] and state(w) == ("DRIVER_PENDING", None) and w.events() == before


@pytest.mark.parametrize("cost", ["", " ", {}, False, 2], ids=str)
def test_unreadable_cost_version_is_unknown(w, monkeypatch, cost):  # noqa: F811
    """바뀐 것이 아니라 모르는 것이다. 제안을 닫지 않고 미룬다."""
    cars(w, "V2")
    agree(w)

    async def estimate(*args):
        return []
    monkeypatch.setattr(supply, "source", (estimate, cost))
    assert run(w, lambda c: supply.load(c, ["B"]))["route_cost_version"] is None
    assert consume(w, w.supply(cost=cost)) is None and handoffs(w) == [(1, True)] and state(w) == ("DRIVER_PENDING", None)
    assert consume(w) == w.pid()
    decline(w, "V1")
    assert ask(w, 1, w.supply(cost=cost))["error"] == "ROUTE_COST_UNKNOWN" and len(attempts(w)) == 1


def test_hand_over_locks_the_drivers_first(w, monkeypatch):  # noqa: F811
    """기사 → 구역·예약 → 인계 순서다. 인계를 잠갔을 때 기사와 근무는 이미 잠겨 있다."""
    agree(w)
    lock_handoff, taken = repository.lock_handoff, []

    async def check(conn, *args):
        locked = await lock_handoff(conn, *args)
        for table, key in (("drivers", "D-V1"), ("shifts", "S-V1")):
            free = w.sql(f"select 1 from {table} where {table[:-1]}_id = %s for update skip locked", key)
            taken.append(not free)
        return locked
    monkeypatch.setattr(repository, "lock_handoff", check)
    assert consume(w) == w.pid() and taken == [True, True]


# --- 거절

def test_declining_before_the_request_changes_nothing(w):  # noqa: F811
    to_requested(w)
    before = w.events()
    w.set("13:04:25")
    assert decline(w, "V1")["error"] == "STALE_ATTEMPT" and attempts(w) == [(1, "D-V1", None, None)] and w.events() == before


def test_declining_twice_gives_the_first_result(w):  # noqa: F811
    to_requested(w)
    first = decline(w, "V1")
    before = w.events()
    again = decline(w, "V1")
    assert again["outcome"] == "REPLAY" and again["data"] == {**first["data"], "duplicate": True} and w.events() == before


def test_only_the_asked_driver_can_decline_this_turn(w):  # noqa: F811
    cars(w, "V2")
    to_requested(w)
    with pytest.raises(ApiError) as e:
        decline(w, "V2")
    assert e.value.error == "NOT_REQUESTED_DRIVER"
    assert decline(w, "V1", 2)["error"] == "STALE_ATTEMPT" and decline(w, "V1", version=2)["error"] == "STALE_VERSION"
    assert attempts(w) == [(1, "D-V1", None, None)]


def test_decline_waits_until_the_hand_over_is_complete(w):  # noqa: F811
    """첫 요청은 있는데 인계가 끝나지 않은 것으로 남아 있다. 다시 넘기면 같은 요청을 확인하고 이어 간다."""
    to_requested(w)
    w.sql(UNSENT)
    with pytest.raises(repo.DispatchLost):
        decline(w, "V1")
    assert ask(w, 1)["error"] == "NOT_HANDED_OVER" and settle(w) == 0 and attempts(w) == [(1, "D-V1", None, None)]
    assert consume(w) == w.pid() and handoffs(w) == [(1, False)] and len(w.events("dispatch.requested")) == 1
    assert decline(w, "V1")["outcome"] == "APPLIED"


# --- 만료와 어긋난 기록

def test_dispatch_settles_after_the_hand_over(w):  # noqa: F811
    """넘긴 뒤에는 배차만 만료를 처리한다. 기사의 시간 초과는 그 차례만, 전체 마감은 제안을 닫는다."""
    to_requested(w)
    w.set("13:04:41")
    assert close(w) == 0 and settle(w) == 1 and attempts(w) == [(1, "D-V1", None, "TIMEOUT")]
    assert state(w) == ("DRIVER_PENDING", None) and settle(w) == 0
    w.set("13:05:32")
    assert close(w) == 0 and sum(run(w, *[_settle] * 4)) == 1 and state(w) == ("CLOSED", "RECHECK_FAILED")
    assert len(w.events("dispatch.failed")) == 2
    assert_released(w)


async def _settle(conn):
    from dispatch import expiry
    return await expiry.settle(conn)


def test_request_never_outlives_the_hold(w):  # noqa: F811
    agree(w)
    w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at("13:04:38"))
    assert consume(w) == w.pid()
    assert w.sql("select p.expires_at, r.expires_at, q.expires_at from proposals p join reservations r using (proposal_id)"
                 " join driver_requests q using (proposal_id)") == [(w.at("13:04:38"),) * 3]
    w.set("13:04:38")
    assert decline(w, "V1")["error"] == "RECHECK_FAILED" and state(w) == ("CLOSED", "RECHECK_FAILED")
    assert_released_before_the_limit(w)


def assert_released_before_the_limit(w):  # noqa: F811
    assert w.statuses() == {"C-1042": "UNMATCHED", "C-1043": "REQUESTED"} and w.count("driver_requests", "closed_at is null") == 0
    assert w.count("reservations", "status = 'HELD'") == w.count("dispatch_member_holds") == 0


def book_benefits(w, *participants):  # noqa: F811
    """접수할 때처럼 한 사람마다 쿠폰 2,000원과 300포인트를 잡아 둔다."""
    for p in participants:
        member = w.member(p)
        w.add("payment_methods", member_id=member, token_ref=f"card-{p}", card_company="가짜카드", last_four="0001")
        # 쿠폰 만료는 테스트 시계가 아니라 now()와 비교한다
        coupon = w.one("insert into coupons (member_id, coupon_code, name, amount, condition, expires_at)"
                       " values (%s, 'FIRST_POOL', '첫 같이 타기 쿠폰', 2000, 'POOL_ONLY', now() + interval '1 day') returning coupon_id", member)
        w.sql("insert into benefit_entries (member_id, kind, action, amount, request_key) values (%s, 'POINT', 'ISSUE', 500, %s)", member, f"give-{p}")
        card = w.one("select method_id from payment_methods where token_ref = %s", f"card-{p}")
        run(w, lambda c, m=member, p=p, card=card, coupon=coupon: prepare_payment(
            c, member_id=m, participant_id=p, payment_type="CARD", method_id=card, coupon_id=coupon, point_amount=300))
    assert returned(w) == {p: 0 for p in participants}


def returned(w):  # noqa: F811
    """{잡아 둔 참여자: 돌려준 줄 수}. 쿠폰과 포인트를 모두 돌려주면 2다."""
    return dict(w.sql("select participant_id, count(*) filter (where action = 'RELEASE') from benefit_entries"
                      " where participant_id is not null group by participant_id"))


def end_one_call(w, *participants):  # noqa: F811
    """기사에게 묻는 사이 C-1042의 대기 시간만 끝난다."""
    agree(w)
    book_benefits(w, *participants)
    w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at("13:04:38"))
    assert consume(w) == w.pid()
    w.set("13:04:38")


def test_only_the_unmatched_call_gets_its_benefits_back(w):  # noqa: F811
    end_one_call(w, "P1", "P2", "P3")
    assert decline(w, "V1")["error"] == "RECHECK_FAILED"
    assert_released_before_the_limit(w)
    assert returned(w) == {"P1": 2, "P2": 2, "P3": 0}
    assert sorted(w.sql("select member_id, sum(amount) from benefit_entries where kind = 'POINT' group by member_id")) == [
        (w.member("P1"), 500), (w.member("P2"), 500), (w.member("P3"), 200)]
    assert close(w) == 0 and returned(w) == {"P1": 2, "P2": 2, "P3": 0}


def test_three_declines_keep_the_benefits(w):  # noqa: F811
    """기사를 못 찾아도 두 호출은 다시 찾으므로 돌려주지 않는다."""
    cars(w, "V2", "V4")
    agree(w)
    book_benefits(w, "P1", "P3")
    assert consume(w) == w.pid()
    for no, vehicle in enumerate(("V1", "V2", "V4"), 1):
        decline(w, vehicle, no)
        done = ask(w, no)
    assert done["data"]["close_reason"] == "NO_DRIVER"
    assert set(w.statuses().values()) == {"REQUESTED"} and returned(w) == {"P1": 0, "P3": 0}


def test_member_who_left_the_party_also_gets_benefits_back(w):  # noqa: F811
    end_one_call(w, "P1", "P2")
    w.sql("update party_members set invite_status = 'CANCELED' where participant_id = 'P1'")
    assert run(w, _settle) == 1
    assert_released_before_the_limit(w)
    assert returned(w) == {"P1": 2, "P2": 2}


def test_failed_return_undoes_the_end_of_the_call(w, monkeypatch):  # noqa: F811
    end_one_call(w, "P1", "P2")
    tables = ("calls", "proposals", "reservations", "driver_requests", "dispatch_member_holds", "call_events", "dispatch_events", "outbox", "benefit_entries")

    def seen():
        return [w.sql(f"select t::text from {table} t order by 1") for table in tables]
    before, release_benefits = seen(), repo.release_benefits

    async def fail_second(conn, participant_id):
        if participant_id == "P2":
            raise RuntimeError("반환 실패")
        await release_benefits(conn, participant_id)
    with monkeypatch.context() as m:
        m.setattr(repo, "release_benefits", fail_second)
        with pytest.raises(RuntimeError, match="반환 실패"):
            decline(w, "V1")
    assert seen() == before
    assert decline(w, "V1")["error"] == "RECHECK_FAILED" and returned(w) == {"P1": 2, "P2": 2}


def test_limit_moved_after_the_hand_over_moves_every_deadline(w):  # noqa: F811
    to_requested(w)
    w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at("13:04:38"))
    assert settle(w) == 0
    assert w.sql("select p.expires_at, r.expires_at, q.expires_at, (route_plan->>'total_expires_at')::timestamptz from proposals p"
                 " join reservations r using (proposal_id) join driver_requests q using (proposal_id)") == [(w.at("13:04:38"),) * 4]


@pytest.mark.parametrize("change, why", [("update zones set status = 'CLOSED' where zone_id = 'B'", "PLACE_CLOSED"),
                                         ("delete from dispatch_member_holds where member_id = 'M-P1'", "MEMBER_BUSY"),
                                         ("update offer_parties set reply_receipt = null where call_id = 'C-1042'", "CONSENT_MISSING")],
                         ids=["구역", "회원", "동의"])
def test_broken_hold_opens_no_next_request(w, change, why):  # noqa: F811
    cars(w, "V2")
    to_requested(w)
    decline(w, "V1")
    w.sql(change)
    assert ask(w, 1)["error"] == "RECHECK_FAILED" and len(attempts(w)) == 1 and state(w) == ("CLOSED", "RECHECK_FAILED")
    assert w.sql("select reason from dispatch_events where kind = 'CLOSED'") == [(why,)] * 2  # 일행마다 하나씩 남는다


@pytest.mark.parametrize("change", ["update dispatch_events set notified_at = created_at where kind = 'DRIVER_SEARCH_REQUESTED'",
                                    "delete from dispatch_events where kind = 'DRIVER_SEARCH_REQUESTED'"], ids=["완료만", "기록 없음"])
def test_hand_over_without_a_request_is_released(w, change):  # noqa: F811
    agree(w)
    w.sql(change)
    assert consume(w) is None and close(w) == 0
    assert settle(w) == 1 and settle(w) == 0
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and w.count("driver_requests") == 0 and w.statuses() == BOTH
    assert_released(w)


def test_unfinished_hand_over_past_the_first_driver_is_closed(w):  # noqa: F811
    cars(w, "V2")
    to_requested(w)
    decline(w, "V1")
    assert ask(w, 1)["outcome"] == "APPLIED"
    w.sql(UNSENT)
    assert consume(w) is None
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and detail(w) == ["HANDOFF_LOST"] and handoffs(w) == [(1, False)]
    assert len(attempts(w)) == len(w.events("dispatch.request_closed")) == 2  # 묻고 있던 기사에게도 끝났다고 알린다
    assert_released(w)


@pytest.mark.parametrize("path", ["다음 차례", "정리"])
def test_accepted_turn_without_a_trip_asks_no_one_else(w, path):  # noqa: F811
    """수락한 차례가 있는데 제안은 아직 기사를 찾는 중이다. 다음 기사에게 묻지 않고 닫는다."""
    cars(w, "V2")
    to_requested(w)
    w.sql("update driver_requests set decision = 'ACCEPTED', close_reason = 'ACCEPTED', replied_at = requested_at, closed_at = requested_at")
    if path == "정리":
        assert settle(w) == 1 and settle(w) == 0
    else:
        assert ask(w, 1)["error"] == "RECHECK_FAILED"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and len(attempts(w)) == len(w.events("dispatch.requested")) == 1 and w.statuses() == BOTH
    assert_released(w)


@pytest.mark.parametrize("path", ["거절", "다음 차례", "정리"])
def test_missing_first_request_is_closed(w, path):  # noqa: F811
    """1번 요청은 없고 2번만 남아 있다."""
    to_requested(w)
    w.sql("update driver_requests set attempt_no = 2")
    if path == "정리":
        assert settle(w) == 1 and settle(w) == 0
    else:
        assert (ask(w, 2) if path == "다음 차례" else decline(w, "V1", 2))["error"] == "RECHECK_FAILED"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and len(attempts(w)) == 1 and w.statuses() == BOTH
    assert_released(w)


def test_party_only_needs_no_hand_over(w):  # noqa: F811
    assert hold_alone(w)["outcome"] == "APPLIED"
    pid = w.one("select proposal_id from proposals")

    def go(c):
        return service.open_attempt(c, pid, 1, 0, w.supply())
    done = race(w, go, go)
    assert [d["outcome"] for d in done] == ["APPLIED", "REPLAY"] and w.count("driver_requests") == 1


# --- 도착 시각 자료

def test_supply_without_a_source_is_unknown(w):  # noqa: F811
    assert run(w, lambda c: supply.load(c, ["B"])) == {"route_cost_version": None, "etas": {}}


def test_supply_keeps_only_clear_answers(w, monkeypatch):  # noqa: F811
    for vehicle in ("V2", "V3", "V4", "V5", "V6"):
        w.driver(vehicle, seen="13:04:00")
    asked = []

    async def estimate(pickup, candidates, depart_at):
        asked.append((pickup["pickup_point_id"], [c["vehicle_id"] for c in candidates]))
        return [{"vehicle_id": "V2", "status": "OK", "eta": w.z("13:09:00")}, {"vehicle_id": "V3", "status": "NO_ROUTE", "eta": None},
                {"vehicle_id": "V4", "status": "OK", "eta": "soon"}, {"vehicle_id": "V5", "status": "OK", "eta": w.z("13:09:00")},
                {"vehicle_id": "V5", "status": "OK", "eta": w.z("13:10:00")}, {"vehicle_id": "V6", "status": "TIMEOUT"}, {"vehicle_id": ["V2"]}, None]
    monkeypatch.setattr(supply, "source", (estimate, "MAP-2"))
    found = run(w, lambda c: supply.load(c, ["B"]))
    assert asked == [("POINT-01", ["V2", "V3", "V4", "V5", "V6"])]  # 지점에서 기다리는 V1은 묻지 않는다
    assert found["route_cost_version"] == "MAP-2" and {k: (v["status"], v["eta"]) for k, v in found["etas"].items()} == {
        ("S-V2", "B"): ("OK", w.at("13:09:00")), ("S-V3", "B"): ("NO_ROUTE", None)}


@pytest.mark.parametrize("error", [TimeoutError, RuntimeError])
def test_supply_failure_is_unknown_not_an_error(w, monkeypatch, error):  # noqa: F811
    w.driver("V2", seen="13:04:00")

    async def fail(*args):
        raise error
    monkeypatch.setattr(supply, "source", (fail, "MAP-2"))
    assert run(w, lambda c: supply.load(c, ["B"])) == {"route_cost_version": "MAP-2", "etas": {}}
