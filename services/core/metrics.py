"""Prometheus 지표 한곳. 이름은 platform 층의 ServiceMonitor·KEDA·대시보드가 그대로 쓴다."""
from fastapi import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

http_requests = Counter("nmm_http_requests", "HTTP 요청 수", ["path", "status"])
http_seconds = Histogram("nmm_http_request_seconds", "HTTP 처리 시간", ["path"])
ws_connections = Gauge("nmm_ws_connections", "열린 WebSocket 수")
ws_events_sent = Counter("nmm_ws_events_sent", "앱으로 보낸 이벤트 수")
match_tick_seconds = Histogram("nmm_match_tick_seconds", "매칭 한 차례 시간")
match_groups = Counter("nmm_match_groups", "편성한 조 수")
pool_waiting = Gauge("nmm_pool_waiting", "대기 풀 인원")
traffic_links = Gauge("nmm_traffic_links", "길찾기에 쓰는 실시간 도로 수")


def endpoint():
    # mount("/metrics")는 /metrics/ 로 307을 보내서, 라우트로 바로 준다
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
