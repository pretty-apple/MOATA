"""모두 미탑승인데 끝나지 않고 남은 운행을 찾아 끝낸다. 칸과 기사를 풀고 잡아 둔 쿠폰·포인트를 돌려준다.

    python -m tools.end_absent_trips            # 찾아서 보여 주기만 한다
    python -m tools.end_absent_trips --apply    # 끝낸다. 여러 번 돌려도 운행마다 한 번만 끝난다

마지막 미탑승을 저장해도 운행을 끝내지 않던 이전 서버가 남긴 것을 정리한다. 새 서버를 배포해 이전 서버가 모두 꺼진 뒤에 돌리고,
한 번 더 돌려 0건인지 확인한다. 이전 버전으로 되돌렸다가 다시 올린 때도 같다.
끝난 값: 0 모두 처리함(또는 보여 주기만 함), 1 끝내지 못한 운행이 있음.
"""
import argparse
import asyncio
import logging
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).parents[1]))
from core.config import database_url
from dispatch import cancel

log = logging.getLogger(__name__)


async def main(is_applied: bool) -> int:
    ended = failed = 0
    async with await psycopg.AsyncConnection.connect(database_url()) as conn:
        found = await cancel.find_absent_trips(conn)
        for trip in found:
            print(trip["trip_id"])
            if not is_applied:
                continue
            try:
                ended += await cancel.settle_absent_trip(conn, trip)
            except Exception:  # 하나가 실패해도 나머지는 끝낸다. 실패한 운행은 그대로 남는다
                log.exception("운행 %s를 끝내지 못함", trip["trip_id"])
                failed += 1
    print(f"찾음 {len(found)}, 끝냄 {ended}, 실패 {failed}")
    return int(failed > 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="보여 주기만 하지 않고 끝낸다")
    sys.exit(asyncio.run(main(parser.parse_args().apply)))
