"""배차 복구 워커: 만료 정리, 첫 기사 요청 인계, 다음 기사 요청. 아직 배포 설정에 넣지 않았다.

DISPATCH_ETA_BASE_URL(길찾기 내부 원점)과 DISPATCH_ROUTE_COST_VERSION이 없거나 틀리면 만료 정리만 되고 기사 요청은 미뤄진다.
즉시 단독·일행 전용 시작은 run의 solo로 공급자를 받을 때만 돈다. 시연 환경에서 DISPATCH_SOLO_VENUE_ID(행사장 ID)를 주면 켜진다.
기다리는 동승 호출의 첫 제안과 끝난 동승 호출을 다시 등록하는 회차는 DISPATCH_POOL_VENUE_ID를 줄 때만 돈다.
둘 중 하나라도 켜면 API 프로세스와 DISPATCH_ROUTE_COST_VERSION이 같아야 하고, 이 프로세스에도 NAV_GRAPH_FILE이 있어야 한다.
"""
import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Awaitable, Callable
from datetime import timedelta
from functools import partial
from urllib.parse import urlsplit

import httpx
from psycopg_pool import AsyncConnectionPool

from core.config import database_url
from dispatch import eta, group_rematch, pickup_change, pipeline, pool_offers, pool_sources, recovery, rematch_handoff, reregistration
from dispatch import reservation_registration
from dispatch import solo_sources as sources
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


def solo_sources() -> pipeline.SoloPerCall | None:
    """시연용 공급자(#453). 행사장을 지정하지 않으면 단독 시작은 차단된다. 운영 기준은 #287에서 정한다."""
    venue_id = os.getenv("DISPATCH_SOLO_VENUE_ID", "").strip()
    version = os.getenv("DISPATCH_ROUTE_COST_VERSION", "")  # API와 글자 그대로 같아야 해서 다듬지 않는다
    if venue_id and not version.strip():
        log.warning("DISPATCH_ROUTE_COST_VERSION이 없어 혼자 타기 배차를 켜지 않음")
    return sources.venue_sources(venue_id, version) if venue_id and version.strip() else None


def reservation_sources() -> pipeline.SoloSources | None:
    """예약 확보의 공급자를 조립하는 곳. 보행·비용 공급이 없으면 등록과 마감 해제만 돌고 확보는 하지 않는다."""
    return None


def pool_supply(connect) -> reregistration.Supply | None:
    """거절·무응답, 상대 취소, 기사 취소 뒤 다시 찾을 동승 호출의 시연용 공급자. 행사장을 지정하지 않으면 다시 등록하지 않는다."""
    given = _pool_venue()
    return pool_sources.venue_supply(connect, *given) if given else None


def waiting_offers(connect) -> Callable[[], Awaitable[dict]] | None:
    """기다리는 동승 호출의 첫 제안을 시작하는 시연용 회차. 행사장을 지정하지 않으면 시작하지 않는다."""
    given = _pool_venue()
    if given and os.getenv("MOATA_SUMO") == "1":
        from sumo_link.seed import check_local
        check_local()
        return pool_offers.venue_offers(connect, *given, arrival_retry=timedelta(seconds=5))
    return pool_offers.venue_offers(connect, *given) if given else None


def _pool_venue() -> tuple[str, str] | None:
    venue_id = os.getenv("DISPATCH_POOL_VENUE_ID", "").strip()
    version = os.getenv("DISPATCH_ROUTE_COST_VERSION", "")
    if venue_id and not version.strip():
        log.warning("DISPATCH_ROUTE_COST_VERSION이 없어 동승 제안과 재등록을 켜지 않음")
    return (venue_id, version) if venue_id and version.strip() else None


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
              is_resuming: bool = False, solo: pipeline.SoloSources | pipeline.SoloPerCall | None = None,
              reservation: pipeline.SoloSources | None = None, pool: reregistration.Supply | None = None,
              waiting: Callable[[], Awaitable[dict]] | None = None, first: FirstOffer | None = None) -> None:
    """stop이 켜지면 돌던 회차를 마치고 끝낸다. 만료 정리는 느린 길찾기를 기다리지 않게 따로 돈다."""
    # solo나 first를 받으면 비용 버전의 근거는 그 공급자 하나다. 시작 때 값으로 고정하지 않는다
    supplied = solo or reservation
    current = supplied.cost_version if supplied and supplied.cost_version else first.cost.cost_version if first else cost_version
    async with pipeline.process(estimate, current):
        ports = pipeline.recovery_ports(connect)
        cursors = ["", "", "", 0, "", "", "", "", ""]

        async def hand_over():
            _, cursors[0] = await recovery.hand_off(ports, cursors[0])
            _, cursors[1] = await recovery.follow_up(ports, cursors[1])
            if (is_resuming or pool) and cost_version:  # 다시 등록한 작업을 제안까지 잇는다. is_resuming은 시험에서만 켠다
                given = {"evidence": first.held} if first else {}
                _, cursors[2] = await pipeline.resume(connect, cost_version, cursors[2], **given)

        async def start_solo():  # 공급이 느려도 인계를 늦추지 않게 따로 돈다
            _, cursors[3] = await pipeline.start_solo(connect, solo, cursors[3])

        async def register_reservations():  # 마감 해제와 등록은 공급이 없거나 멈춰도 돈다
            _, cursors[4] = await reservation_registration.advance(connect, cursors[4])

        async def hold_reservations():
            _, cursors[5] = await pipeline.hold_reservations(connect, reservation, cursors[5])

        async def register_released():
            if pool:
                _, cursors[6] = await reregistration.run_released(connect, pool, cursors[6])

        async def register_rematches():  # 해제 기록과 재탐색 의뢰는 한쪽이 실패해도 다른 쪽을 막지 않는다
            if pool:
                _, cursors[7] = await rematch_handoff.hand_off(connect, partial(reregistration.register_rematch, connect, pool), cursors[7])

        async def register_kept_pairs():
            if pool:
                _, cursors[8] = await group_rematch.run_kept(connect, pool, cursors[8])

        steps = [
            lambda: recovery.expire(ports), hand_over, start_solo, register_reservations, hold_reservations,
            register_released, register_rematches, register_kept_pairs,
            lambda: pickup_change.sweep(connect, cost_version)]
        if waiting:
            steps.append(waiting)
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
                      solo=solo_sources(), reservation=reservation_sources(), pool=pool_supply(db.connection),
                      waiting=waiting_offers(db.connection))


if __name__ == "__main__":
    asyncio.run(main())
