"""일반 API의 격리, 테스트 결제 제한과 시연 입력 검증. TraCI 설치 없이도 실행한다."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from boarding import voice
from sumo_link.plan import forecast
from sumo_link.seed import check_local, VENUE


def test_sumo_routes_disabled_by_default(monkeypatch):
    monkeypatch.delenv("MOATA_SUMO", raising=False)
    from api import app
    assert all("/sumo" not in getattr(route, "path", "") for route in app.routes)


def test_prepare_only_local_fake_pg(monkeypatch):
    settings = {
        "MOATA_SUMO": "1",
        "DATABASE_URL": "postgresql://nmm@127.0.0.1:15541/moata_sumo",
        "REDIS_URL": "redis://127.0.0.1:16541/0",
        "FAKE_PG": "1",
        "DISPATCH_POOL_VENUE_ID": VENUE,
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    check_local()
    for key in settings:
        monkeypatch.delenv(key)
        with pytest.raises(RuntimeError):
            check_local()
        monkeypatch.setenv(key, settings[key])


def test_forecast_uses_score_and_preserves_capacity():
    planned = forecast()
    assert planned["buckets"][0] != forecast(gap=1)["buckets"][0]
    assert sum(planned["demand"].values()) == 30
    assert set(planned["order"]) == {"A", "B", "C"}
    for wave in planned["waves"]:
        assert all(0 <= z["new_count"] <= 10 for z in wave["zones"])


def test_local_recognition_requires_landmark_and_filters_contact(monkeypatch):
    monkeypatch.setenv("MOATA_SUMO", "1")
    monkeypatch.setattr(voice, "FAKE", True)

    def ask(heard, follow=None):
        return asyncio.run(voice.summarize(heard, "FIND_VEHICLE", "어디 계세요?", follow, []))

    vague = ask("승차장에 있어요")
    assert not vague.is_clear and vague.follow_up_question == "앞에 무엇이 보이나요?"
    assert "주황색 기둥" in ask("요금소 앞, 주황색 기둥 옆이에요", vague.follow_up_question).summary
    assert not ask("요금소 010-1234-5678").is_clear


def test_parked_fix_is_committed_before_alighting_and_not_written_again(monkeypatch):
    pytest.importorskip("traci")
    from psycopg.errors import DeadlockDetected
    from sumo_link import live

    world = SimpleNamespace(
        snapshot=lambda: dict(lat=37.476593, lng=126.982543, leg=2, stopped=True, heading=90, meters=0),
        routes={("lake", "east"): SimpleNamespace(seconds=600, meters=5000)}, left=0, leg=2, time=1200,
    )
    room = live.Link(world)
    room.session, room.shift = "driver", "shift"
    save = AsyncMock(side_effect=[DeadlockDetected(), True])
    publish = AsyncMock()
    monkeypatch.setattr(live.presence, "receive", save)
    monkeypatch.setattr(live, "r", SimpleNamespace(publish=publish))

    async def park():
        assert not room.driver()["stopped"]
        await room.publish()
        assert not room.driver()["stopped"]
        publish.assert_not_awaited()
        await room.publish()
        assert room.driver()["stopped"]
        room.published -= 60  # 미터를 입력하는 동안 정차 위치를 재전송하지 않는다.
        await room.publish()
        assert save.await_count == 2
        publish.assert_awaited_once()

    asyncio.run(park())
