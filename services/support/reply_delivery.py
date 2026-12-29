"""접수한 답변을 문의 상세에 공개한다. 푸시와 실시간 전달은 커밋 이후 별도 작업이다."""
import asyncio
import logging
import time
from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from core.config import database_url
from core.outbox import add_event
from notifications.events import CASE_EVENTS, repair_case_notices

log = logging.getLogger(__name__)
BATCH = 20
MAX_DELAY = 8
WARN_AFTER = 5
REPAIR_WINDOW = 500


@dataclass
class Sweep:
    # ID는 순회 위치일 뿐 접수 순서가 아니다. 실패한 트랜잭션 밖에서도 위치를 지킨다.
    after: str = ""
    end: str = ""
    backlog: int = 0
    delay: float = 0
    uncertain: str | None = None
    pending: bool = False

    def pause(self, pending: bool, failed: bool) -> float:
        self.backlog = self.backlog + 1 if pending else 0
        if self.backlog and self.backlog % WARN_AFTER == 0:
            log.warning("문의 답변 처리 적체: %d회 연속", self.backlog)
        self.delay = min(MAX_DELAY, max(1, self.delay * 2)) if failed else 0
        return self.delay or (0.05 if pending else 1)


async def deliver_one(conn: AsyncConnection, sweep: Sweep) -> bool:
    async with conn.transaction():
        await conn.execute("set local lock_timeout = '500ms'")
        await conn.execute("set local statement_timeout = '3s'")
        if sweep.uncertain:
            # 직전 COMMIT의 응답을 받지 못했다. 새 연결에서 상태와 키를 함께 재확인하되 SENT를 다시 쓰지 않는다.
            checked = await (await conn.execute(
                "select r.status, c.member_id is null or e.reply_id is not null from replies r join cases c using (case_id)"
                f" left join ({CASE_EVENTS}) e on e.reply_id = r.reply_id where r.reply_id = %s", (sweep.uncertain,))).fetchone()
            if not checked or (checked[0] == "SENT" and not checked[1]):
                log.error("문의 답변 커밋 결과와 이벤트 연결 불일치")
            sweep.uncertain = None
        if not sweep.end:
            # 새 ID가 계속 늘어도 낮은 ID와 잠겼던 행으로 돌아온다.
            sweep.end, = await (await conn.execute("select coalesce(max(reply_id), '') from replies where status = 'QUEUED'")).fetchone()
            if not sweep.end:
                sweep.pending = False
                return False
        row = await (await conn.execute(
            "select r.reply_id, r.case_id, c.member_id, c.driver_id from replies r join cases c using (case_id)"
            " where r.status = 'QUEUED' and r.reply_id > %s and r.reply_id <= %s"
            " order by r.reply_id limit 1 for update of r skip locked", (sweep.after, sweep.end))).fetchone()
        if not row:
            sweep.after = sweep.end = ""
            # 잠긴 행도 장기 적체 감시에 포함한다.
            sweep.pending = bool(await (await conn.execute("select 1 from replies where status = 'QUEUED' limit 1")).fetchone())
            return False
        reply_id, case_id, member, driver = row
        sweep.after = reply_id
        if (member is None) == (driver is None):
            raise ValueError("문의 접수자 불일치")
        updated = await conn.execute(
            "update replies set status = 'SENT', sent_at = clock_timestamp()"
            " where reply_id = %s and case_id = %s and status = 'QUEUED'", (reply_id, case_id))
        if updated.rowcount != 1:
            raise ValueError("답변 상태 불일치")
        if member is not None:
            await add_event(conn, "case.replied", "CASE", case_id, {}, dedupe_key=reply_id)
            # add_event는 키 충돌을 무시한다. 이미 발행됐거나 다른 사건인 키로 공개하지 않는다.
            match = await (await conn.execute(
                f"{CASE_EVENTS} and r.reply_id = %s and c.case_id = %s and c.member_id = %s"
                " and o.published_at is null for share of o", (reply_id, case_id, member))).fetchone()
            if not match:
                raise ValueError("답변 이벤트 키 충돌")
        sweep.uncertain = reply_id
    sweep.uncertain = None
    return True


async def consume(db: AsyncConnectionPool, sweep: Sweep) -> float:
    failed = False
    for _ in range(BATCH):
        before = sweep.after
        try:
            async with db.connection() as conn:
                if not await deliver_one(conn, sweep):
                    return sweep.pause(sweep.pending, failed or sweep.pending)
        except Exception as exc:
            # 커밋 응답을 잃어도 다음 순회는 QUEUED만 다시 잠근다. SENT와 이벤트는 함께 남는다.
            log.warning("문의 답변 처리 보류: %s", type(exc).__name__)
            failed = True
            if before == sweep.after:
                break  # 연결·조회 장애면 같은 작업을 연속 호출하지 않는다
    return sweep.pause(True, failed)


async def run() -> None:
    sweep = Sweep()
    after, next_repair = 0, 0.0
    async with AsyncConnectionPool(database_url(), min_size=1, max_size=1, open=False, timeout=3) as db:
        while True:
            delay = await consume(db, sweep)
            if time.monotonic() >= next_repair:
                try:
                    async with db.connection() as conn:
                        after = await repair_case_notices(conn, after, REPAIR_WINDOW)
                except Exception as exc:
                    log.warning("문의 앱 알림 보충 보류: %s", type(exc).__name__)
                next_repair = time.monotonic() + (1 if after else 30)
            await asyncio.sleep(delay)
