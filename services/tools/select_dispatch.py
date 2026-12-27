r"""원 요청·A 결과·B 상태 파일로 배차 후보를 고른다.

services/에서 실행한다. 선택 JSON은 stdout에, 탈락 근거는 stderr에 한 줄씩 쓴다.
명령이 시작된 때를 state.now로 보고, 원 요청의 deadline까지 고르지 못하면 버린다.
    python -m tools.select_dispatch \\
        --request request.json --result result.json --state state.json
"""

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from dispatch.selection import evaluate_selection


def read_json(path):
    text = Path(path).read_text(encoding="utf-8")
    return json.loads(text, parse_constant=_reject_constant)


def _reject_constant(name):
    """Python은 NaN과 Infinity를 읽지만 JSON 표준에는 없는 값이다."""
    raise ValueError(f"JSON에 쓸 수 없는 값: {name}")


def write_json(value, stream):
    """ASCII로 쓴다. 단독 서로게이트가 든 ID도 유효한 UTF-8 JSON이 된다."""
    print(json.dumps(value), file=stream)


def main() -> int:
    started = time.monotonic()
    parser = argparse.ArgumentParser(description="배차 후보를 고릅니다")
    for name in ("request", "result", "state"):
        parser.add_argument(f"--{name}", required=True, help=f"{name} JSON 파일")
    args = parser.parse_args()
    try:
        result, state = read_json(args.result), read_json(args.state)
        try:
            request = read_json(args.request)
        except FileNotFoundError:
            request = None  # 원 요청이 없으면 MISSING_REQUEST로 폐기한다.
        if isinstance(state, dict):
            state = {**state, "request": request}
        evaluation = evaluate_selection(
            result, state, elapsed=lambda: time.monotonic() - started
        )
    except (OSError, ValueError, RecursionError) as error:
        print(f"입력 오류: {error}", file=sys.stderr)
        return 2
    for diagnostic in evaluation.diagnostics:
        write_json(asdict(diagnostic), sys.stderr)
    write_json(evaluation.selection, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
