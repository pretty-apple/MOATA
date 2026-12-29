"""#295 재탐색 선택을 기존 복구 API에 잇는다. 실행기가 없으면 지금 동작 그대로다. DB를 쓰지 않는다."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from core.http import ApiError
from dispatch import recovery_api
from dispatch import repository as repo

NOW = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)


def state(**changes):
    return {"is_representative": True, "is_trip_active": True, "has_boarded": False, "arrived_at": None,
            "canceled_at": NOW - timedelta(minutes=1), "wait_limits": [NOW + timedelta(minutes=10)], "is_pickup_failed": False} | changes


def names(cap=30000, now=NOW, **changes):
    return recovery_api._choices(state(**changes), now, cap, is_decided=False)


@pytest.fixture
def connected():
    done = []

    async def rematch(conn, call_id, found):
        done.append((call_id, found["trip_id"]))
    recovery_api.connect_rematch(rematch)
    yield done
    recovery_api.connect_rematch(None)


def test_without_an_executor_rematch_is_not_offered():
    assert names() == ["DEPART_WITH_REMAINING", "FREE_CANCEL"]


def test_with_an_executor_rematch_is_offered(connected):
    assert names() == ["REMATCH", "DEPART_WITH_REMAINING", "FREE_CANCEL"]


@pytest.mark.parametrize("kw", [
    {"cap": None}, {"arrived_at": NOW}, {"canceled_at": NOW - timedelta(minutes=5)}, {"wait_limits": [NOW]},
    {"wait_limits": [None]},
], ids=["상한 모름", "기사 도착", "취소 5분 정각", "최초 마감 정각", "마감 없음"])
def test_rematch_needs_its_grounds(connected, kw):
    assert "REMATCH" not in names(**kw)


def test_rematch_is_open_just_before_the_deadline(connected):
    assert "REMATCH" in names(now=NOW + timedelta(minutes=4) - timedelta(seconds=1))


@pytest.mark.parametrize("kw", [{"is_representative": False}, {"has_boarded": True}], ids=["대표 아님", "탑승 뒤"])
def test_nothing_is_offered_to_others_or_after_boarding(connected, kw):
    assert names(**kw) == []


def test_a_saved_choice_closes_the_others(connected):
    assert recovery_api._choices(state(), NOW, 30000, is_decided=True) == []


def call_after(monkeypatch, status="REQUESTED", left=True):
    async def row(conn, query, *args):
        if "from trip_parties" in query:
            return None if left else {"?column?": 1}
        return {"status": status}
    monkeypatch.setattr(repo, "row", row)
    return asyncio.run(recovery_api._rematched(None, "C-1", {"trip_id": "T-1"}))


def test_success_is_what_the_call_says_afterwards(connected, monkeypatch):
    assert call_after(monkeypatch) == "REQUESTED" and connected == [("C-1", "T-1")]


@pytest.mark.parametrize("kw", [{"status": "CONFIRMED"}, {"status": "UNMATCHED"}, {"left": False}], ids=["그대로", "끝남", "배정 남음"])
def test_an_unreleased_call_is_not_reported_as_success(connected, monkeypatch, kw):
    with pytest.raises(ApiError) as e:  # once의 트랜잭션이 되돌려 결정만 남지 않는다
        call_after(monkeypatch, **kw)
    assert e.value.error == "RECOVERY_OPTION_UNAVAILABLE"


def decide(monkeypatch, body, options):
    """잠금 안의 조회를 대신하고 결정 요청을 그대로 태운다."""
    async def trip_of(conn, user, call_id):
        return {"trip_id": "T-1", "state_version": 7, "agreed_cap": 30000, "status_of_call": "CONFIRMED"}

    async def facts(conn, found, call_id):
        return state(), {"options": options, "remaining_passenger_count": 1}

    async def clock(conn):
        return NOW

    async def nothing(*args):
        return None

    async def once(conn, user, key, request_hash, work):
        return await work()

    class Db:
        def connection(self):
            class Held:
                async def __aenter__(_):
                    return object()

                async def __aexit__(_, *args):
                    return False
            return Held()
    for target, name, fake in ((recovery_api, "_trip_of", trip_of), (recovery_api, "_state", facts), (recovery_api, "once", once),
                               (recovery_api, "fingerprint", nothing), (recovery_api, "ok", lambda r, data, message: data),
                               (repo, "clock", clock), (repo, "lock", nothing)):
        monkeypatch.setattr(target, name, fake)
    monkeypatch.setattr(recovery_api, "db", Db())
    return asyncio.run(recovery_api.decide(None, "U-1", "C-1", None, recovery_api.Decision(**body)))


def test_the_app_sends_only_the_choice_and_version(connected, monkeypatch):
    async def rematched(conn, call_id, found):
        return "REQUESTED"
    monkeypatch.setattr(recovery_api, "_rematched", rematched)
    data = decide(monkeypatch, {"state_version": 7, "decision": "REMATCH"}, ["REMATCH"])
    assert data == {"call_id": "C-1", "trip_id": "T-1", "decision": "REMATCH", "call_status": "REQUESTED"}


@pytest.mark.parametrize("body, options, error", [
    ({"state_version": 6, "decision": "REMATCH"}, ["REMATCH"], "STATE_VERSION_CONFLICT"),
    ({"state_version": 7, "decision": "REMATCH"}, ["FREE_CANCEL"], "RECOVERY_OPTION_UNAVAILABLE"),
], ids=["옛 버전", "내지 않은 선택"])
def test_a_stale_or_unoffered_choice_runs_nothing(connected, monkeypatch, body, options, error):
    with pytest.raises(ApiError) as e:
        decide(monkeypatch, body, options)
    assert e.value.error == error and connected == []
