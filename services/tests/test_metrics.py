from fastapi.testclient import TestClient
from prometheus_client import REGISTRY


def test_api_metrics_endpoint():
    import api
    client = TestClient(api.app)  # with 없이 쓰면 lifespan(DB·Redis)을 건너뛴다
    client.post("/api/requests", json={})  # 422: Redis까지 가지 않는 요청
    res = client.get("/metrics", follow_redirects=False)  # Prometheus가 리다이렉트 없이 바로 받아야 한다
    assert res.status_code == 200
    assert 'nmm_http_requests_total{path="/api/requests",status="422"}' in res.text


def test_crashed_request_is_counted_as_500(monkeypatch):
    import api

    async def down():
        raise ConnectionError
    monkeypatch.setattr(api.r, "ping", down)
    labels = {"path": "/api/health", "status": "500"}
    before = REGISTRY.get_sample_value("nmm_http_requests_total", labels) or 0
    assert TestClient(api.app, raise_server_exceptions=False).get("/api/health").status_code == 500
    assert REGISTRY.get_sample_value("nmm_http_requests_total", labels) == before + 1


def test_realtime_metrics_endpoint():
    import realtime
    res = TestClient(realtime.app).get("/metrics", follow_redirects=False)
    assert res.status_code == 200
    assert "nmm_ws_connections" in res.text


def test_pool_waiting_gauge():
    import worker_match
    before = REGISTRY.get_sample_value("nmm_match_groups_total") or 0
    worker_match.record_tick(waiting=7, groups=2, seconds=0.1)
    assert REGISTRY.get_sample_value("nmm_pool_waiting") == 7
    assert REGISTRY.get_sample_value("nmm_match_groups_total") == before + 2
