"""전환 접수를 커밋한 뒤 후속 호출을 배차에 넘긴다 (#302, #303). prepare_after_commit과 recover의 dispatch 자리에 넣는다.

즉시 단독은 배차 워커(pipeline.start_solo)가 저장된 호출을 찾아 등록하므로 여기서 등록하지 않는다. 공급자를 가진 곳이 워커뿐이고,
두 곳에서 등록하면 작업이 겹친다. 일행 전용은 아직 등록 경로가 없다 (#299).
워커의 단독 공급자(worker_dispatch.solo_sources)가 연결되기 전에는 배차되지 않는다.
"""
import logging

from psycopg import AsyncConnection

log = logging.getLogger(__name__)


async def register_follow_up(conn: AsyncConnection, follow_up: dict) -> None:
    """follow_up = {call_id, mode, dispatch_generation}. 저장하지 않으므로 여러 번 불러도 같다.

    이미 커밋한 전환의 응답을 깨지 않도록, 등록할 수 없는 방식은 예외 대신 기록만 남긴다. 그 호출은 최초 대기 마감에 끝난다.
    """
    if follow_up["mode"] != "SOLO":
        log.warning("전환 후속 호출을 배차에 등록할 경로가 없음 %s %s", follow_up["call_id"], follow_up["mode"])
