"""중형 동승 후보를 계산해 JSON으로 출력한다. DB에는 아무것도 쓰지 않는다.

    python -m tools.match_medium input.json      # B(배차)의 계약 0.1 요청 파일. -는 표준 입력
    python -m tools.match_medium --db            # DB의 대기 호출과 자체 길찾기 (NAV_GRAPH_FILE 필요)

끝난 값: 0 계산함, 2 입력이나 설정이 틀림, 3 요청의 deadline이 지났거나 적기 전에 후보가 거듭 만료됨(출력 없음).
"""
import argparse
import asyncio
import logging
import os
import sys
import time
from collections.abc import Callable, Collection
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).parents[1]))
from core.config import database_url  # noqa: E402
from matching.engine import (  # noqa: E402
    CONTRACT_VERSION, LIMIT, Budget, Job, JobResult, MatchInput, MatchResult, OrderCosts, is_on_time, is_on_time_contract, match, match_contract,
    needed_orders, parse_utc, recheck, recheck_contract)

ROUTE_SHARE = 0.8  # 주어진 시간 가운데 길찾기에 쓰는 몫. 나머지는 짝을 고르는 데 남긴다
RESERVE_SHARE, RESERVE_SECONDS = 0.2, 1  # deadline보다 이만큼 먼저 멈춰 결과를 적을 시간을 남긴다
ATTEMPTS = 3  # JSON으로 바꾸는 사이 후보가 만료되면 이만큼까지 다시 본다


def print_on_time(result: JobResult | MatchResult, refresh: Callable[[Any, datetime], JobResult | MatchResult], is_valid: Callable[[Any, datetime], bool],
                  clock: Callable[[], datetime], deadline: datetime | None = None) -> int:
    """JSON으로 바꾼 뒤 적기 직전의 시각에도 마감 전이고 모든 후보가 유효할 때만 적는다. 아니면 다시 보고, 끝내 안 되면 적지 않는다."""
    for _ in range(ATTEMPTS):
        result = refresh(result, clock())
        printed = result.model_dump_json(by_alias=True, indent=2)
        now = clock()
        if deadline and now >= deadline:
            print("deadline이 지나 결과를 내지 않아요", file=sys.stderr)
            return 3
        if is_valid(result, now):
            print(printed)
            return 0
    print("적기 전에 후보가 거듭 만료되어 결과를 내지 않아요", file=sys.stderr)
    return 3


def run_job(text: str, now: datetime, first: Collection[str]) -> int:
    """now는 이 함수를 부른 시각이다. 그 뒤에 흐른 시간은 따로 재서 더한다."""
    began = time.monotonic()
    job = Job.model_validate_json(text)
    left = (job.deadline - now).total_seconds()
    if left <= 0:
        print("deadline이 지나 결과를 내지 않아요", file=sys.stderr)
        return 3
    budget = Budget(began + left - min(RESERVE_SECONDS, left * RESERVE_SHARE), time.monotonic)
    return print_on_time(match_contract(job, now, budget, first), lambda result, at: recheck_contract(job, result, at, budget, first),
                         is_on_time_contract, lambda: now + timedelta(seconds=time.monotonic() - began), job.deadline)


async def find_order_costs(data: MatchInput, points: dict[str, tuple[float, float]], first: Collection[str], deadline: float) -> tuple[OrderCosts, bool]:
    """하차 순서마다 한 번에 달린 길의 비용과, 필요한 것을 다 구했는지.

    구간을 따로 물으면 하차 지점마다 아무 방향으로나 다시 출발해 회전 제약이 사라진다. 그래서 순서 전체를 경유지로 넣어 묻는다.
    """
    from navigation import service as navigation
    from navigation.schemas import RouteIn, RoutePoint
    budget, costs, is_complete = Budget(deadline, time.monotonic), {}, True
    for stops in needed_orders(data.requests, data.excluded_pairs, data.now, budget, first):
        if budget.spent():
            break
        origin, *waypoints, destination = (RoutePoint(point_id=name, lat=points[name][0], lng=points[name][1]) for name in stops)
        asked = RouteIn(depart_at=data.now, origin=origin, waypoints=waypoints, destination=destination)
        try:
            route = await asyncio.wait_for(navigation.calculate_route(asked), max(0.001, deadline - time.monotonic()))
        except TimeoutError:
            is_complete = False
            break
        if route.status == "OK":
            costs[stops] = tuple((leg.duration_seconds, leg.distance_meters) for leg in route.legs)
        elif route.status != "NO_ROUTE":
            is_complete = False
    return costs, is_complete and not budget.stopped


async def read_database(seconds: float, first: Collection[str]) -> tuple[MatchInput, OrderCosts, bool, float]:
    """입력, 길 비용, 비용을 다 구했는지, 입력의 now에 해당하는 time.monotonic() 값."""
    from matching import repository
    from navigation import service as navigation
    async with await psycopg.AsyncConnection.connect(database_url()) as conn:
        requests, points = await repository.load_requests(conn)
        excluded = await repository.excluded_pairs(conn, [q.call_id for q in requests])
        read_at = time.monotonic()
        now = await repository.db_now(conn)
    await navigation.prepare()
    began = time.monotonic()  # 지도를 읽는 시간은 마감에 넣지 않지만 지금 시각에는 넣는다
    data = MatchInput(contract_version=CONTRACT_VERSION, now=now + timedelta(seconds=began - read_at), requests=requests, travel=(),
                      excluded_pairs=excluded)
    return data, *await find_order_costs(data, points, first, began + seconds * ROUTE_SHARE), began


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="중형 동승 후보 계산")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("input", nargs="?", help="계약 0.1 요청 JSON 파일. -는 표준 입력")
    source.add_argument("--db", action="store_true", help="DB의 대기 호출로 계산")
    parser.add_argument("--now", type=parse_utc, help="시험할 때 쓰는 지금 시각. 예: 2026-12-24T13:04:01Z. 없으면 실제 UTC")
    parser.add_argument("--first", action="append", default=[], metavar="CALL_ID", help="지난번에 차례가 오지 않아 먼저 볼 호출. 여러 번 쓸 수 있다")
    parser.add_argument("--limit", type=int, help=f"--db에서 승차 지점과 인원마다 남길 후보 수 (기본 {LIMIT})")
    parser.add_argument("--seconds", type=float, help="--db의 계산 시간 한도. 넘으면 PARTIAL (기본 5)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")

    if args.db:
        limit = LIMIT if args.limit is None else args.limit
        seconds = 5 if args.seconds is None else args.seconds
        if limit < 1 or seconds <= 0:
            parser.error("--limit과 --seconds는 0보다 커야 해요")
        if args.now:
            parser.error("--db는 DB의 시각을 써요")
        if not os.getenv("NAV_GRAPH_FILE"):
            print("NAV_GRAPH_FILE이 없어 이동 시간을 구할 수 없어요", file=sys.stderr)
            return 2
        data, costs, is_complete, began = asyncio.run(read_database(seconds, args.first))
        budget = Budget(began + seconds, time.monotonic)
        return print_on_time(match(data, limit, budget, args.first, is_complete, costs),
                             lambda result, at: recheck(data, result, at, limit, budget, args.first, is_complete, costs),
                             is_on_time, lambda: data.now + timedelta(seconds=time.monotonic() - began))

    if args.limit is not None or args.seconds is not None:
        parser.error("상한과 마감은 요청 안의 값을 써요")
    try:
        text = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
        return run_job(text, args.now or datetime.now(timezone.utc), args.first)
    except ValidationError as e:  # 입력값에는 위치가 있어 어느 칸이 틀렸는지만 알린다
        for error in e.errors(include_input=False, include_url=False):
            print(f"{'.'.join(map(str, error['loc'])) or '입력'}: {error['type']}", file=sys.stderr)
    except OSError as e:
        print(f"입력을 읽지 못했어요: {e.strerror}", file=sys.stderr)
    except UnicodeDecodeError:
        print("입력이 UTF-8이 아니에요", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
