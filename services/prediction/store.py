"""결과를 forecasts 표(0004)에 저장한다.

운영자 승차장 조회(GET /api/v1/admin/pickup-zones)가 이 표를 읽는다.

표에는 미탑승, 대기, 여력 칸만 있다. 신규 인원과 진입로 통과시간은 result.json에만 있다.
shortcut: 표에 유니크 제약이 없어, 같은 예측을 두 번 넣지 않도록 잠금을 잡고 확인한다.
제약을 더하면 on conflict로 바꾼다.
"""

import os

from psycopg.conninfo import conninfo_to_dict

LOCK = 20261227


def is_local(url):
    target = conninfo_to_dict(url)
    return target.get("host") in ("postgres", "localhost", "127.0.0.1") and not (
        target.get("hostaddr") or os.getenv("PGHOSTADDR")
    )


def reject_fake(rows, url):
    """가상 자료로 만든 예측이 운영 화면에 실제 값처럼 보이지 않게 한다."""
    if not is_local(url) and any(
        r["source"] == "SIMULATION" or r["model_version"].startswith("PRACTICE")
        for r in rows
    ):
        raise ValueError("가상 자료로 만든 예측은 로컬 DB에만 저장할 수 있습니다")


def save_forecasts(conn, rows, zones):
    """zones는 {"A": "zone_..."}.

    (저장한 줄, 이미 있던 줄, 값이 없어 뺀 줄) 수를 돌려준다.
    """
    missing = {r["zone_id"] for r in rows} - set(zones)
    if missing:
        raise ValueError(f"승차 구역 ID를 모르는 구역: {', '.join(sorted(missing))}")
    saved = known = empty = 0
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s)", (LOCK,))
        for row in rows:
            for f in row["forecasts"]:
                if (
                    f["waiting_people"] is None
                    or f["wait_seconds"] is None
                    or f["remaining_capacity_people"] is None
                ):
                    empty += 1  # 표의 세 칸은 비울 수 없다. 0으로 채우지 않는다
                    continue
                done = conn.execute(
                    "insert into forecasts (zone_id, as_of, horizon_min, model_ver,"
                    " waiting_est, wait_min, capacity_left_est) select %(zone)s,"
                    " %(at)s, %(horizon)s, %(model)s, %(waiting)s, %(wait)s, %(left)s"
                    " where not exists (select 1 from forecasts where zone_id ="
                    " %(zone)s and as_of = %(at)s and horizon_min = %(horizon)s and"
                    " model_ver = %(model)s)",
                    {
                        "zone": zones[row["zone_id"]],
                        "at": row["as_of"],
                        "horizon": f["horizon_min"],
                        "model": row["model_version"],
                        "waiting": f["waiting_people"],
                        "wait": f["wait_seconds"] // 60,
                        "left": f["remaining_capacity_people"],
                    },
                ).rowcount
                saved, known = saved + done, known + 1 - done
    return saved, known, empty
