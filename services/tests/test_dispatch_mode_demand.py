"""호출 방식을 거듭 바꿔도 같은 사람의 수요는 한 번만 센다 (#306).

1회 전환과 구역·연결·사유 대조는 test_live에 있다. 여기서는 반복 전환과 그 대조군을 저장한 호출에서 집계까지 잇는다.
아직 전환을 실행하는 서비스(#302)가 없어, 저장 모양은 이 파일이 직접 만든다. 서비스 연결의 증거가 아니다.
"""
import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from test_dispatch_store import dsn, w  # noqa: F401

from prediction import live

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
T = datetime(2026, 12, 29, 13, 0, tzinfo=timezone.utc)


def sums(counted, as_of):
    rows = [minutes[as_of] for minutes in counted.values()]
    return tuple(sum(r[name] for r in rows) for name in ("new_people", "canceled_people", "waiting_people"))


def totals(counted):
    """처음부터의 신규·취소 합계와 마지막 분의 대기."""
    rows = [row for minutes in counted.values() for row in minutes.values()]
    return (sum(r["new_people"] for r in rows), sum(r["canceled_people"] for r in rows), sums(counted, max(next(iter(counted.values()))))[2])


def chain(*headcounts):
    """한 구역에서 차례로 바꾼 호출들. count_people이 받는 모양이며 앞 호출은 직전에 취소됐다."""
    calls = []
    for i, people in enumerate(headcounts):
        start = T - timedelta(seconds=600 if i == 0 else 60 - 20 * i)
        moved_in = min(headcounts[i - 1], people) if i else 0
        moved_out = min(people, headcounts[i + 1]) if i + 1 < len(headcounts) else 0
        steps = [(T - timedelta(seconds=60 - 20 * (i + 1)), "CANCELED")] if moved_out else []
        calls.append(("Z", people, start, steps, moved_in, moved_out))
    return calls


@pytest.mark.parametrize("headcounts, expected", [
    ((2, 2), (0, 0, 2)),
    ((2, 2, 2), (0, 0, 2)),
    ((3, 2, 2), (0, 1, 2)),  # 한 명은 떠났다
    ((2, 2, 3), (1, 0, 3)),  # 한 명은 새로 왔다
])
def test_repeated_switches_count_each_person_once(headcounts, expected):
    assert sums(live.count_people(chain(*headcounts), T), T) == expected


@pytest.mark.parametrize("headcounts", [(2, 2), (2, 2, 2)])
def test_switching_never_adds_demand_from_the_start(headcounts):
    counted = live.count_people(chain(*headcounts), T)
    assert sums(counted, T) == (0, 0, 2)
    assert totals(counted) == (2, 0, 2)


def save_call(w, call_id, at, parent=None, zone="B", people=2):
    party = f"PA-{call_id}"  # 호출마다 일행 하나
    w.add("parties", party_id=party, party_status="ACTIVE", mode="PARTY_ONLY")
    w.add("calls", call_id=call_id, party_id=party, policy_id="FARE-12", origin="SRID=4326;POINT(127.0731 37.5154)", origin_name="잠실종합운동장",
          mode="PARTY_ONLY", requested_at=at, wait_limit_at=at + timedelta(minutes=30), payment_type="CARD", request_key=call_id, parent_call_id=parent)
    w.add("call_conditions", call_id=call_id, zone_id=zone, ready_at=at, headcount=people, taxi_type="MEDIUM", gender_rule="ANY",
          max_size=3, walk_limit=8, wait_limit=15, detour_limit=10)


def cancel(w, call_id, at, reason="MODE_CHANGED"):
    w.sql("update calls set status = 'CANCELED' where call_id = %s", call_id)
    w.add("call_events", call_id=call_id, before_status="REQUESTED", after_status="CANCELED", reason=reason, actor="CUSTOMER", occurred_at=at)


def switch(w, old, new, at, parent=..., reason="MODE_CHANGED", **changed):
    cancel(w, old, at, reason)
    save_call(w, new, at, parent=old if parent is ... else parent, **changed)


@pytest.fixture
def base(w):
    """구역 B에서 2명이 10분 전에 부른 호출. 돌려주는 시각은 (원 신청, 첫 전환, 두 번째 전환, 집계 기준)."""
    times = tuple(w.at(clock) for clock in ("13:00:00", "13:09:20", "13:09:40", "13:10:00"))
    save_call(w, "M-1", times[0])
    return times


def aggregated(w, as_of):
    return live.count_people(live.list_calls(w.conn, as_of), as_of)


def counted(w, as_of):
    return sums(aggregated(w, as_of), as_of)


@needs_db
def test_two_stored_switches_keep_two_people(w, base):
    _, first, second, as_of = base
    for old, new, at in (("M-1", "M-2", first), ("M-2", "M-3", second)):
        switch(w, old, new, at)
        assert counted(w, as_of) == (0, 0, 2)
        assert totals(aggregated(w, as_of)) == (2, 0, 2)


@needs_db
@pytest.mark.parametrize("second_switch, expected", [
    ({"parent": None}, (2, 2, 2)),  # 사유만 넘기고 부모가 빠졌다
    ({"parent": "M-1"}, None),  # 한 부모에 후속 둘은 저장되지 않는다
    ({"reason": "CHANGE_OF_PLAN"}, (2, 2, 2)),  # 일반 재예약
    ({"zone": "A"}, (2, 2, 2)),
    ({"people": 1}, (0, 1, 1)),
    ({"people": 3}, (1, 0, 3)),
])
def test_wrong_or_changed_link_does_not_cancel_out_demand(w, base, second_switch, expected):
    _, first, second, as_of = base
    switch(w, "M-1", "M-2", first)
    if expected is None:
        with pytest.raises(psycopg.errors.UniqueViolation) as refused:
            switch(w, "M-2", "M-3", second, **second_switch)
        assert refused.value.diag.constraint_name == "calls_parent_call_id_key"
        return
    switch(w, "M-2", "M-3", second, **second_switch)
    assert counted(w, as_of) == expected


@needs_db
def test_rolled_back_switch_leaves_demand_as_it_was(w, base):
    _, first, _, as_of = base
    before = counted(w, as_of)
    with pytest.raises(RuntimeError), w.conn.transaction():
        switch(w, "M-1", "M-2", first)
        raise RuntimeError("후속 저장 뒤 실패")
    assert counted(w, as_of) == before == (0, 0, 2)
