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
CANCEL_SECONDS = 2  # 취소한 예측을 기다려 주는 시간
GATHER_SECONDS = 15  # 호출과 기사의 답은 이만큼 모아서 다시 계산한다
RETRY_SECONDS = 5
# 잠깐 겹친 것이라 1분을 기다리지 않는다. 통제가 바뀐 것은 통제 반복이 깨운다
RETRIED = ("BUSY", "STALE_MAP", "STALE_CONTROL", "STALE_PLAN")
log = logging.getLogger("uvicorn.error")
_stuck: set[asyncio.Task] = set()  # 취소해도 끝나지 않는 예측. 저장은 막았고, 프로세스가 끝날 때만 문제가 된다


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
              walk=None, settings=None, interval: float = INTERVAL, plan_interval: float = PLAN_SECONDS, plan_limit: float = PLAN_LIMIT_SECONDS,
              gather_seconds: float = GATHER_SECONDS) -> None:
    """stop이 켜지면 통제·종료는 돌던 회차를 마치고, 계산하던 계획은 버리고 끝낸다."""
    ticks = [asyncio.Event() for _ in range(3)]
    is_read = asyncio.Event()  # 통제를 한 번 읽기 전에는 계획할 수 없다
    seen: dict[str, tuple] = {}

    waking: dict[float, asyncio.TimerHandle] = {}

    def wake_plan(delay: float) -> None:
        """delay 뒤에 계획을 깨운다. 호출이 이어져도 delay마다 한 번만 깨운다."""
        loop = asyncio.get_running_loop()
        if delay not in waking or waking[delay].when() <= loop.time():
            waking[delay] = loop.call_later(delay, ticks[2].set)

    async def apply_controls():
        async with connect() as conn:
            await ledger.apply_controls(conn, venue_id)
            fixed, moving = await ledger.read_signal(conn, venue_id)
        if seen and seen["fixed"] != fixed:
            wake_plan(0)
        elif seen and seen["moving"] != moving:
            wake_plan(gather_seconds)
        seen.update(fixed=fixed, moving=moving)
        is_read.set()

    async def close_finished():
        async with connect() as conn:
            await ledger.close_finished(conn, venue_id)

    async def plan():
        if not (forecast and estimate):
            return
        dropped = asyncio.Event()
        work = asyncio.create_task(cycle.run(connect, venue_id, origins, forecast, estimate, walk=walk, settings=settings, is_dropped=dropped.is_set))
        leave = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({work, leave}, timeout=plan_limit, return_when=asyncio.FIRST_COMPLETED)
        finally:
            leave.cancel()
            if not work.done():  # 답하지 않는 예측 하나가 다음 계획과 종료를 막지 않게 한다
                dropped.set()
                await _drop(work)
        if dropped.is_set():
            if not stop.is_set():
                raise PlanningError("TIMEOUT")
        elif work.cancelled():  # 예측이 스스로 취소됐다. 워커를 멈추라는 뜻이 아니다
            raise PlanningError("FORECAST_CANCELED")
        else:
            if str(work.exception()) in RETRIED or not work.exception() and work.result()[2]:
                wake_plan(RETRY_SECONDS)
            work.result()

    async def end():
        await stop.wait()
        is_read.set()
        for tick in ticks:
            tick.set()

    async def plans():
        await is_read.wait()
        await _every(stop, ticks[2], plan_interval, plan)

    await asyncio.gather(_every(stop, ticks[0], interval, apply_controls), _every(stop, ticks[1], interval, close_finished), plans(), end())


async def _drop(work: asyncio.Task) -> None:
    work.cancel()
    await asyncio.wait({work}, timeout=CANCEL_SECONDS)
    if work.done():
        work.cancelled() or work.exception()
    else:
        log.warning("예측이 취소에 응하지 않음")
        _stuck.add(work)
        work.add_done_callback(_stuck.discard)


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


async def _main():
    await main()
    if _stuck:  # asyncio.run은 남은 작업이 끝나기를 끝없이 기다린다
        os._exit(0)


if __name__ == "__main__":
    asyncio.run(_main())
