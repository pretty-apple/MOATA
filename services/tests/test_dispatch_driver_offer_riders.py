"""#346 D06 재조회의 인원·하차지 확인."""
import asyncio

import pytest
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import driver_offer_riders as riders
from dispatch import repository as repo


def person(pid="R", role="REPRESENTATIVE", status="ACTIVE", dropoff="POINT"):
    return {"participant_id": pid, "role": role, "status": status, "dropoff": dropoff, "dropoff_address": "서울 송파구"}


def solo(headcount=2, people=None, **changes):
    call = {"mode": "SOLO", "limits": {"headcount": headcount, "taxi_type": "MEDIUM"}, "people": [person()] if people is None else people}
    return {"C-1": call | changes}


def pool():
    return {f"C-{i}": {"mode": "EXTERNAL_POOL", "limits": None, "people": [person(f"P{i}")]} for i in (1, 2)}


@pytest.mark.parametrize("seats", [1, 2, 4])
def test_one_representative_stands_for_everyone_in_a_solo_call(seats):
    assert riders.is_whole(solo(seats), [["R"]], seats, [seats])


@pytest.mark.parametrize("calls, stops, seats, held", [
    (solo(2), [["R"]], 3, [3]), (solo(2), [["R"]], 2, [1]), (solo(2), [["R"]], 2, []), (solo(2), [["R"]], 2, [2, 2]),
    (solo(5), [["R"]], 5, [5]), (solo(2), [["X"]], 2, [2]), (solo(2), [["R"], ["R"]], 2, [2]), (solo(2), [["R"], []], 2, [2]),
    (solo(2), [], 2, [2]), (solo(2, [person(status="SUSPENDED")]), [["R"]], 2, [2]), (solo(2, [person(dropoff=None)]), [["R"]], 2, [2]),
    (solo(2, [person(role="MEMBER")]), [["R"]], 2, [2]), (solo(2, [person(), person("M", "MEMBER")]), [["R"]], 2, [2]),
    (solo(2, []), [["R"]], 2, [2]), (solo(2, limits=None), [["R"]], 2, [2]), (solo(2), [["R"]], True, [True]), ({}, [["R"]], 1, [1]),
], ids=["좌석 변조", "확보 좌석 다름", "확보 없음", "확보 두 건", "5명", "다른 대표", "중복 하차", "빈 정차", "정차 없음", "이용 정지",
        "하차지 없음", "대표 아님", "참여자 둘", "참여자 없음", "조건 없음", "불리언 좌석", "호출 없음"])
def test_an_altered_solo_offer_is_not_shown(calls, stops, seats, held):
    assert not riders.is_whole(calls, stops, seats, held)


def test_a_pool_still_needs_every_seat_to_alight_exactly_once():
    assert riders.is_whole(pool(), [["P1"], ["P2"]], 2, [2])
    for stops in ([["P1"]], [["P1"], ["P1"]], [["P1"], ["X"]]):
        assert not riders.is_whole(pool(), stops, 2, [2])
    assert not riders.is_whole(pool(), [["P1"], ["P2"]], 3, [3])
    assert not riders.is_whole(pool(), [["P1"]], 1, [1])  # 좌석을 맞춰 줄여도 빠진 사람이 있으면 안 된다


def test_read_shapes_the_rows_without_locking(monkeypatch):
    row = {"call_id": "C-1", "mode": "SOLO", "headcount": 2, "taxi_type": "MEDIUM", **person()}
    asked = []

    async def rows(conn, query, *values):
        asked.append(query)
        return [row] if query == riders.PEOPLE else [{"seat_count": 2}]
    monkeypatch.setattr(repo, "rows", rows)
    calls, held = asyncio.run(riders.read(None, "PR-1"))
    assert riders.is_whole(calls, [["R"]], 2, held)
    assert not any("for update" in q or "for share" in q for q in asked)


def test_the_queries_match_the_stored_shape(w):  # noqa: F811
    assert run(w, lambda c: riders.read(c, "PR-none")) == ({}, [])
