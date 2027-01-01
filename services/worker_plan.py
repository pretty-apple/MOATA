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
from planning.spatial import site_map
from planning.supply import ledger
from worker_dispatch import eta_source

INTERVAL = 1
PLAN_SECONDS = 60
PLAN_LIMIT_SECONDS = 90  # 계획의 수명보다 짧아야 한다. 늦게 끝난 계획은 어차피 저장하지 못한다
CANCEL_SECONDS = 2  # 취소한 예측을 기다려 주는 시간
MAX_STUCK = 3  # 취소해도 끝나지 않는 예측이 이만큼 쌓이면 하나가 끝날 때까지 예측을 부르지 않는다
STEP_SECONDS = 15  # 통제·종료 반영이 DB를 기다리는 한도. 넘기면 끊고 다음 회차에 다시 한다
WATCH_SECONDS = 3  # 변경 확인의 한도. 읽기만 하므로 짧게 끊어 종료를 늦추지 않는다
GATHER_SECONDS = 15  # 호출과 기사의 답은 이만큼 모아서 다시 계산한다
RETRY_SECONDS = 5
# 잠깐 겹친 것이라 1분을 기다리지 않는다. 통제가 바뀐 것은 통제 반복이 깨운다
RETRIED = ("BUSY", "STALE_MAP", "STALE_CONTROL", "STALE_PLAN")
log = logging.getLogger("uvicorn.error")


def forecast_source() -> cycle.Forecast | None:
    """예측 공급자를 조립하는 곳. 예측 모듈이 붙기 전에는 통제와 종료만 반영하고 계획은 만들지 않는다."""
    return None


async def _every(stop: asyncio.Event, wake: asyncio.Event, interval: float, step, limit: float | None = STEP_SECONDS) -> None:
    """interval마다, 또는 wake가 켜지면 바로 돈다. limit을 넘긴 회차는 끊는다."""
    while not stop.is_set():
        wake.clear()
        try:
            async with asyncio.timeout(limit):
                await step()
        except PlanningError as e:
            log.warning("승차 지점 계획을 저장하지 않음: %s", e)
        except Exception as e:  # 남은 일은 DB에 있다. 다음 회차에 다시 한다
            log.warning("승차 지점 계획 회차 실패: %s", type(e).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), interval)


async def run(connect, stop: asyncio.Event, venue_id: str, origins: list[str], *, forecast: cycle.Forecast | None = None, estimate=None,
              walk=site_map.find_walk, settings=None, interval: float = INTERVAL, plan_interval: float = PLAN_SECONDS, plan_limit: float = PLAN_LIMIT_SECONDS,
              gather_seconds: float = GATHER_SECONDS) -> bool:
    """stop이 켜지면 통제·종료는 돌던 회차를 마치고, 계산하던 계획은 버리고 끝낸다. 끝나지 않는 예측이 남았는지를 준다."""
    ticks = [asyncio.Event() for _ in range(4)]
    stuck: set[asyncio.Task] = set()  # 취소해도 끝나지 않는 예측. 저장은 막았다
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
        is_read.set()

    async def watch():
        """무엇이 바뀌었는지 보고 계획을 앞당긴다. 호출 표가 잠겨 기다려도 통제 반영은 멈추지 않는다."""
        async with connect() as conn:
            fixed, moving = await ledger.read_signal(conn, venue_id)
        if seen and seen["fixed"] != fixed:
            wake_plan(0)
        elif seen and seen["moving"] != moving:
            wake_plan(gather_seconds)
        seen.update(fixed=fixed, moving=moving)

    async def close_finished():
        async with connect() as conn:
            await ledger.close_finished(conn, venue_id)

    async def plan():
        if not (forecast and estimate):
            return
        if len(stuck) >= MAX_STUCK:
            raise PlanningError("FORECAST_STUCK")
        dropped = asyncio.Event()
        work = asyncio.create_task(cycle.run(connect, venue_id, origins, forecast, estimate, walk=walk, settings=settings, is_dropped=dropped.is_set))
        leave = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({work, leave}, timeout=plan_limit, return_when=asyncio.FIRST_COMPLETED)
        finally:
            leave.cancel()
            if not work.done():  # 답하지 않는 예측 하나가 다음 계획과 종료를 막지 않게 한다
                dropped.set()
                await _drop(work, stuck)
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
        await _every(stop, ticks[2], plan_interval, plan, None)

    await asyncio.gather(_every(stop, ticks[0], interval, apply_controls), _every(stop, ticks[1], interval, close_finished),
                         _every(stop, ticks[3], interval, watch, WATCH_SECONDS), plans(), end())
    return bool(stuck)


async def _drop(work: asyncio.Task, stuck: set) -> None:
    work.cancel()
    await asyncio.wait({work}, timeout=CANCEL_SECONDS)
    # 꺼내 읽지 않은 예외는 asyncio가 내용까지 로그에 남긴다. 예측의 오류 글에는 승객 정보가 있을 수 있다
    work.add_done_callback(lambda t: t.cancelled() or t.exception())
    if not work.done():
        log.warning("예측이 취소에 응하지 않음")
        stuck.add(work)
        work.add_done_callback(stuck.discard)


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
            return await run(db.connection, stop, venue_id, origins, forecast=forecast_source(), estimate=estimate)


async def _main():
    if await main():  # asyncio.run은 남은 예측이 끝나기를 끝없이 기다린다
        os._exit(0)


if __name__ == "__main__":
    asyncio.run(_main())
