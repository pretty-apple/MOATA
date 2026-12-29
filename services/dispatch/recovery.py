import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

log = logging.getLogger("uvicorn.error")


@dataclass
class Ports:
    """A·#106이 제공할 함수. 여기서는 순서와 격리만 맡는다."""
    close_expired: Callable[[], Awaitable[int]]
    settle: Callable[[], Awaitable[int]]
    pending_handoffs: Callable[[str, int], Awaitable[list[str]]]
    collect_supply: Callable[[str], Awaitable[dict]]
    consume: Callable[[str, dict], Awaitable[str | None]]
    pending_follow_ups: Callable[[str, int], Awaitable[list[tuple[str, int, int]]]]
    open_attempt: Callable[[str, int, int, dict], Awaitable[dict]]


async def expire(ports: Ports) -> int:
    closed = 0
    for step in (ports.close_expired, ports.settle):
        try:
            closed += await step()
        except Exception as e:
            log.warning("만료 정리 실패: %s", type(e).__name__)
    return closed


async def each(fetch, handle, key, after: str, limit: int) -> tuple[dict, str]:
    items = await fetch(after, limit)
    if not items and after:
        after, items = "", await fetch("", limit)
    done = {}
    for item in items:
        try:
            if (answer := await handle(item)) is not None:
                done[key(item)] = answer
        except Exception as e:
            log.warning("배차 복구 실패: %s", type(e).__name__)
    return done, key(items[-1]) if items else ""


async def hand_off(ports: Ports, after: str = "", limit: int = 20) -> tuple[list[str], str]:
    """(첫 요청까지 저장한 제안, 다음 시작점). 보류·실패한 건이 뒤의 건을 막지 않는다."""
    async def handle(proposal_id):
        return await ports.consume(proposal_id, await ports.collect_supply(proposal_id))
    done, after = await each(ports.pending_handoffs, handle, str, after, limit)
    return list(done), after


async def follow_up(ports: Ports, after: str = "", limit: int = 20) -> tuple[dict, str]:
    async def handle(item):
        proposal_id, version, last_no = item
        return await ports.open_attempt(proposal_id, version, last_no, await ports.collect_supply(proposal_id))
    return await each(ports.pending_follow_ups, handle, lambda item: item[0], after, limit)


async def run_once(ports: Ports, cursors: tuple[str, str] = ("", "")) -> tuple[str, str]:
    await expire(ports)
    _, first = await hand_off(ports, cursors[0])
    _, later = await follow_up(ports, cursors[1])
    return first, later
