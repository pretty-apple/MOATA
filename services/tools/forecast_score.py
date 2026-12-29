"""저장한 예측이 실제로 얼마나 맞았는지 본다. "지금 인원이 그대로"라고 했을 때와 견준다.

docker compose exec api python tools/forecast_score.py             지난 24시간
docker compose exec api python tools/forecast_score.py --hours 3
"""

import argparse
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).parents[1]))
from core.config import database_url  # noqa: E402

SCORE = """select f.model_ver, f.horizon_min, count(*), avg(abs(f.waiting_est -
    later.waiting)), avg(abs(now_.waiting - later.waiting))
    from forecasts f join zone_metrics now_ on now_.zone_id = f.zone_id and
        now_.bucket_at = f.as_of
    join zone_metrics later on later.zone_id = f.zone_id and later.bucket_at = f.as_of +
        make_interval(mins => f.horizon_min)
    where f.as_of > now() - make_interval(hours => %s) group by 1, 2 order by 1, 2"""


def main():
    parser = argparse.ArgumentParser(description="예측 채점")
    parser.add_argument("--hours", type=int, default=24)
    args = parser.parse_args()
    with psycopg.connect(database_url()) as conn:
        rows = conn.execute(SCORE, (args.hours,)).fetchall()
    if not rows:
        print(
            "채점할 예측이 아직 없어요. 예측하고 5분이 지나야 실제 값과 견줄 수 있어요"
        )
    for model, horizon, n, error, same in rows:
        print(
            f"{model:<14} {horizon:>2}분 뒤  예측 {n}건  평균 오차 {error:.1f}명  (지금"
            f" 인원 그대로면 {same:.1f}명)"
        )


if __name__ == "__main__":
    main()
