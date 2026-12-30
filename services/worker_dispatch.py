"""배차 복구 워커: 만료 정리, 첫 기사 요청 인계, 다음 기사 요청. 아직 배포 설정에 넣지 않았다.

DISPATCH_ETA_BASE_URL(길찾기 내부 원점)과 DISPATCH_ROUTE_COST_VERSION이 없거나 틀리면 만료 정리만 되고 기사 요청은 미뤄진다.
즉시 단독 시작은 run의 solo로 공급자를 받을 때만 돈다. main은 solo_sources()가 주는 것을 넘기며, 지금은 운영 공급자가 없어 None이다.
첫 동승 제안(FirstOffer)은 검증 프로세스가 run의 first로 넘길 때만 돈다. main은 넘기지 않는다.
"""
import asyncio
import contextlib
import logging
import os
import signal
from urllib.parse import urlsplit

import httpx
from psycopg_pool import AsyncConnectionPool

from core.config import database_url
from dispatch import eta, pickup_change, pipeline, recovery
from matching import first_offer
from navigation import service as navigation
from navigation import traffic

INTERVAL = 1
log = logging.getLogger("uvicorn.error")


def _origin(url: str | None) -> str | None:
    """자격 증명·쿼리·경로가 없는 http(s) 원점만 받는다."""
    try:
        parts = urlsplit(url or "")
        parts.port
    except ValueError:
        return None
    is_origin = (parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc
                 and parts.path in ("", "/") and "?" not in url and "#" not in url)
    return f"{parts.scheme}://{parts.netloc}" if is_origin else None


@contextlib.asynccontextmanager
async def eta_source(url: str | None, transport: httpx.AsyncBaseTransport | None = None):
    if not (origin := _origin(url)):
        yield None
        return
    async with httpx.AsyncClient(base_url=origin, trust_env=False, follow_redirects=False, transport=transport) as client:
        yield eta.http_estimator(client)


@contextlib.asynccontextmanager
async def navigation_lifecycle():
    """이 프로세스의 도로망과 교통 갱신. 비용 버전은 프로세스마다 달라 비용을 계산하는 프로세스가 직접 연다."""
    try:
        await navigation.prepare()
        yield
    finally:
        await traffic.stop()


def solo_sources() -> pipeline.SoloSources | None:
    """운영 공급자를 조립하는 곳. 보행(#287)과 비용(#288)이 아직 없어 단독 시작은 차단된다."""
    return None


class FirstOffer:
    """정해 준 두 호출의 첫 제안을 한 번 만드는 단계. 검증 프로세스만 만들어 run에 넘긴다.

    cost는 dispatch.route_cost_supply.traffic_source가 준 것이다. 배차 잠금 안에서도 물으므로 그 clock이 run의 연결 풀을 함께 쓰면 안 된다.
    중간에 오류로 끊긴 작업은 held에 남은 근거로 다음 회차에 잇는다. 근거는 이 객체에만 있어, 다시 시작하면 그 작업은 마감까지 두고 그 뒤 새로 계산한다.
    """

    def __init__(self, call_ids: list[str], points: list[dict], *, walks, cost, demo: bool = False):
        self.call_ids, self.points, self.walks, self.cost, self.demo = call_ids, points, walks, cost, demo
        self.held, self.is_done = {}, False  # held = {작업: 근거}. 많아야 하나다
        self._given = ()

    async def step(self, connect) -> None:
        if self.is_done:
            return

        async def submit(*given, evidence):
            self.held, self._given = {evidence.job_id: evidence}, given
            return await pipeline.offer(connect, *given, evidence=evidence)
        if self.held:
            evidence, = self.held.values()
            done = await submit(*self._given, evidence=evidence)
        else:
            done = await first_offer.offer_guarded(connect, self.call_ids, self.points, walks=self.walks, cost=self.cost, submit=submit, demo=self.demo)
        replies = (done["data"] or {}).get("proposals") or []
        self.is_done = bool(replies) and all(r["outcome"] in ("APPLIED", "REPLAY") for r in replies)
        if self.is_done or not replies:  # 거절됐거나 제안할 조가 없으면 다음 회차에 새 작업으로 다시 계산한다
            self.held = {}


async def run(connect, stop: asyncio.Event, *, estimate=None, cost_version: str | None = None, interval: float = INTERVAL,
              is_resuming: bool = False, solo: pipeline.SoloSources | None = None, first: FirstOffer | None = None) -> None:
    """stop이 켜지면 돌던 회차를 마치고 끝낸다. 만료 정리는 느린 길찾기를 기다리지 않게 따로 돈다."""
    # solo나 first를 받으면 비용 버전의 근거는 그 공급자 하나다. 시작 때 값으로 고정하지 않는다
    current = solo.cost_version if solo and solo.cost_version else first.cost.cost_version if first else cost_version
    async with pipeline.process(estimate, current):
        ports = pipeline.recovery_ports(connect)
        cursors = ["", "", "", 0]

        async def hand_over():
            _, cursors[0] = await recovery.hand_off(ports, cursors[0])
            _, cursors[1] = await recovery.follow_up(ports, cursors[1])
            if is_resuming and cost_version:  # 시험에서만 켠다
                given = {"evidence": first.held} if first else {}
                _, cursors[2] = await pipeline.resume(connect, cost_version, cursors[2], **given)

        async def start_solo():  # 공급이 느려도 인계를 늦추지 않게 따로 돈다
            _, cursors[3] = await pipeline.start_solo(connect, solo, cursors[3])

        steps = [lambda: recovery.expire(ports), hand_over, start_solo, lambda: pickup_change.sweep(connect, cost_version)]
        if first:
            steps.append(lambda: first.step(connect))
        await asyncio.gather(*(_every(stop, interval, step) for step in steps))


async def _every(stop: asyncio.Event, interval: float, step) -> None:
    while not stop.is_set():
        try:
            await step()
        except Exception as e:  # 남은 일은 DB에 있다. 다음 회차에 다시 한다
            log.warning("배차 복구 회차 실패: %s", type(e).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), interval)


async def main():
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    async with AsyncConnectionPool(database_url(), min_size=1, max_size=4, open=False) as db:
        async with eta_source(os.getenv("DISPATCH_ETA_BASE_URL")) as estimate, navigation_lifecycle():
            print("배차 복구 워커 시작", flush=True)
            await run(db.connection, stop, estimate=estimate, cost_version=os.getenv("DISPATCH_ROUTE_COST_VERSION"),
                      solo=solo_sources())


if __name__ == "__main__":
    asyncio.run(main())
