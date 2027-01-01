"""승차 지점 계획 워커: 통제·종료 반영과 계획 계산. 아직 배포 설정에 넣지 않았다. 실배차와 알림을 보내지 않는다.

통제와 종료는 1초마다 따로 돌아 예측·지도·기사 위치 조회가 멈춰도 막힌 곳의 추천을 닫는다.
PLANNING_VENUE_ID(행사장)와 PLANNING_ORIGINS(국가지점번호 격자, 쉼표로 구분)가 없으면 시작하지 않는다.
"""
import asyncio
import contextlib
import logging
import os
import signal

from psycopg_pool import AsyncConnectionPool

from core.config import database_url
from planning import cycle
from planning.contract import PlanningError
from planning.supply import ledger
from worker_dispatch import eta_source

INTERVAL = 1
PLAN_SECONDS = 60
PLAN_LIMIT_SECONDS = 90  # 계획의 수명보다 짧아야 한다. 늦게 끝난 계획은 어차피 저장하지 못한다
RETRY_SECONDS = 5
RETRIED = ("BUSY", "STALE_MAP")  # 잠깐 겹친 것이라 1분을 기다리지 않는다. 통제가 바뀐 것은 통제 반복이 깨운다
log = logging.getLogger("uvicorn.error")


def forecast_source() -> cycle.Forecast | None:
    """예측 공급자를 조립하는 곳. 예측 모듈이 붙기 전에는 통제와 종료만 반영하고 계획은 만들지 않는다."""
    return None


async def _every(stop: asyncio.Event, wake: asyncio.Event, interval: float, step) -> None:
    """interval마다, 또는 wake가 켜지면 바로 돈다."""
    while not stop.is_set():
        wake.clear()
        try:
            await step()
        except PlanningError as e:
            log.warning("승차 지점 계획을 저장하지 않음: %s", e)
        except Exception as e:  # 남은 일은 DB에 있다. 다음 회차에 다시 한다
            log.warning("승차 지점 계획 회차 실패: %s", type(e).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), interval)


async def run(connect, stop: asyncio.Event, venue_id: str, origins: list[str], *, forecast: cycle.Forecast | None = None, estimate=None,
              walk=None, settings=None, interval: float = INTERVAL, plan_interval: float = PLAN_SECONDS, plan_limit: float = PLAN_LIMIT_SECONDS) -> None:
    """stop이 켜지면 통제·종료는 돌던 회차를 마치고, 계산하던 계획은 버리고 끝낸다."""
    ticks = [asyncio.Event() for _ in range(3)]
    seen = {}

    async def apply_controls():
        async with connect() as conn:
            await ledger.apply_controls(conn, venue_id)
            version = await ledger.read_control_version(conn, venue_id)
        if seen.get("version") != version:  # 통제가 바뀌면 1분을 기다리지 않고 다시 계산한다
            seen["version"] = version
            ticks[2].set()

    async def close_finished():
        async with connect() as conn:
            await ledger.close_finished(conn, venue_id)

    async def plan():
        if not (forecast and estimate):
            return
        work = asyncio.create_task(cycle.run(connect, venue_id, origins, forecast, estimate, walk=walk, settings=settings))
        leave = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait({work, leave}, timeout=plan_limit, return_when=asyncio.FIRST_COMPLETED)
        finally:
            leave.cancel()
            if not work.done():  # 답하지 않는 예측 하나가 다음 계획과 종료를 막지 않게 한다
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
        if work in done:
            if str(work.exception()) in RETRIED:
                asyncio.get_running_loop().call_later(RETRY_SECONDS, ticks[2].set)
            work.result()
        elif not stop.is_set():
            raise PlanningError("TIMEOUT")

    async def end():
        await stop.wait()
        for tick in ticks:
            tick.set()

    await asyncio.gather(_every(stop, ticks[0], interval, apply_controls), _every(stop, ticks[1], interval, close_finished),
                         _every(stop, ticks[2], plan_interval, plan), end())


async def main():
    venue_id = os.getenv("PLANNING_VENUE_ID", "").strip()
    origins = [o for o in os.getenv("PLANNING_ORIGINS", "").replace(" ", "").split(",") if o]
    if not venue_id or not origins:
        raise SystemExit("PLANNING_VENUE_ID와 PLANNING_ORIGINS가 필요합니다")
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    async with AsyncConnectionPool(database_url(), min_size=1, max_size=4, open=False) as db:
        async with eta_source(os.getenv("DISPATCH_ETA_BASE_URL")) as estimate:
            print("승차 지점 계획 워커 시작", flush=True)
            await run(db.connection, stop, venue_id, origins, forecast=forecast_source(), estimate=estimate)


if __name__ == "__main__":
    asyncio.run(main())
