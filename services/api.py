"""API 서버: 앱을 만들고 기능별 라우터를 연결한다."""
import os
import time
from contextlib import asynccontextmanager, nullcontext

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from accounts.pool_preferences import router as pool_preferences_router
from accounts.router import router as accounts_router
from backoffice.customers import router as admin_customers_router
from backoffice.moderation import router as moderation_router
from backoffice.router import router as backoffice_router
from boarding.router import router as boarding_router
from boarding.safety_router import router as safety_router
from calls.router import router as calls_router
from party.groups import router as groups_router
from party.plan_router import router as party_plan_router
from core import http, metrics
from core.db import db
from core.redis import r
from dispatch.admin_api import router as dispatch_admin_router
from dispatch.driver_trip import router as driver_trip_router
from dispatch import eta, pipeline
from dispatch.contact_api import router as contact_api_router
from dispatch.driver_api import router as driver_api_router
from dispatch.recovery_api import router as recovery_api_router
from dispatch.router import router as dispatch_router
from drivers.router import router as drivers_router
from fares.estimate_router import router as fare_estimate_router
from matching.router import router as matching_router
from navigation import service as navigation
from navigation import traffic
from navigation.demo import router as nav_demo_router
from navigation.router import router as navigation_router
from notifications.router import router as notifications_router
from payments.router import router as payments_router
from places.router import router as places_router
from prediction.replays import router as replays_router
from prediction.router import router as prediction_router
from reservations.router import router as reservations_router
from rides.router import router as rides_router
from saved_places.router import router as saved_places_router
from support.admin_cases import router as admin_cases_router
from support.lost_items import router as lost_items_router
from support.router import router as support_router
from support.customer_router import router as customer_support_router
from trips.customer_router import router as customer_trips_router
from trips.route import router as trip_route_router
from trips.router import router as trips_router


def dispatch_process():
    """DISPATCH_ENABLED=1일 때만 대표 응답에 배차를 연결한다. 기사 응답과 복구 워커가 준비되기 전에는 503으로 둔다."""
    if os.getenv("DISPATCH_ENABLED") != "1":
        return nullcontext()
    return pipeline.process(eta.service_estimator(), os.getenv("DISPATCH_ROUTE_COST_VERSION"))


@asynccontextmanager
async def lifespan(app):
    await db.open()  # 테이블은 배포 전에 마이그레이션(alembic upgrade head)이 만든다
    try:
        await navigation.prepare()
        link = nullcontext()
        if os.getenv("MOATA_SUMO") == "1":
            from sumo_link.live import connect
            link = connect()
        async with dispatch_process(), link:
            yield
    finally:
        await traffic.stop()
        await db.close()


app = FastAPI(title="nmm api", lifespan=lifespan)
http.install(app)
if os.getenv("MOATA_SUMO") == "1":
    from sumo_link.router import router as sumo_router
    from sumo_link.presentation import display, download
    app.include_router(sumo_router)
    app.include_router(display)
    app.include_router(download)
app.add_api_route("/metrics", metrics.endpoint, include_in_schema=False)
app.include_router(rides_router)
app.include_router(accounts_router)
app.include_router(pool_preferences_router)
app.include_router(driver_trip_router)
app.include_router(saved_places_router)
app.include_router(drivers_router)
app.include_router(backoffice_router)
app.include_router(admin_customers_router)
app.include_router(moderation_router)
app.include_router(notifications_router)
app.include_router(groups_router)
app.include_router(party_plan_router)
app.include_router(boarding_router)
app.include_router(safety_router)
app.include_router(places_router)
app.include_router(calls_router)
app.include_router(reservations_router)
app.include_router(support_router)
app.include_router(customer_support_router)
app.include_router(admin_cases_router)
app.include_router(lost_items_router)
app.include_router(customer_trips_router)
app.include_router(payments_router)
app.include_router(prediction_router)
app.include_router(replays_router)
app.include_router(matching_router)
app.include_router(dispatch_admin_router)
app.include_router(fare_estimate_router)
app.include_router(trips_router)
app.include_router(dispatch_router)
app.include_router(trip_route_router)
app.include_router(driver_api_router)
app.include_router(recovery_api_router)
app.include_router(contact_api_router)
app.include_router(navigation_router)
app.include_router(nav_demo_router)
app.mount("/admin", StaticFiles(directory="admin", html=True, check_dir=False))


@app.middleware("http")
async def record(request: Request, call_next):
    t0 = time.perf_counter()
    status = 500
    try:
        res = await call_next(request)
        status = res.status_code
        return res
    finally:
        route = request.scope.get("route")
        path = route.path if route else "other"  # /api/groups/{gid}/confirm 처럼 템플릿으로 묶어야 지표가 폭증하지 않는다
        if path != "/metrics":
            metrics.http_requests.labels(path, status).inc()
            metrics.http_seconds.labels(path).observe(time.perf_counter() - t0)


@app.get("/api/health")  # ALB가 경로 앞부분을 떼지 않으므로 모든 경로를 /api 아래에 둔다
async def health():
    await r.ping()
    async with db.connection() as conn:
        await conn.execute("select 1")
    return {"ok": True}
