"""일반 API의 격리, 테스트 결제 제한과 시연 입력 검증. TraCI 설치 없이도 실행한다."""
import asyncio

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
