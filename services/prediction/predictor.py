"""한 분의 예측.

입력 검사·관측·처리율은 기준선 코드를 쓰고, 세 목표만 모델 값으로 바꾼 뒤 파생값을 다시
계산한다.
"""

from prediction import baseline, contract
from prediction.features import build_road_features, build_zone_features


def predict(
    current,
    minutes,
    passages,
    as_of,
    *,
    entrances=None,
    observations=None,
    model=None,
    source="SIMULATION",
):
    """model이 없으면 기준선 결과다.

    입력이 명세와 다르면 ValueError를 내고 아무것도 만들지 않는다.
    """
    result = baseline.predict(
        current,
        minutes,
        passages,
        as_of,
        entrances=entrances,
        observations=observations,
        **({"model": model.version} if model else {}),
    )
    for row in result:
        row["source"] = source
    if model is None:
        return result
    history = baseline.history(current, minutes, as_of)
    zones = [build_zone_features(history[row["zone_id"]], as_of) for row in result]
    values = model.predict_zone(zones)
    for n, (row, x) in enumerate(zip(result, zones)):
        roads = model.predict_road(
            [build_road_features(x, road) for road in row["entrance_observations"]]
        )
        for item in row["forecasts"]:
            h = item["horizon_min"]
            waiting = values[f"waiting_{h}m"][n]
            wait, left, level = contract.calculate_pressure(
                waiting, item["capacity_people_per_min"]
            )
            item.update(
                new_request_people=values[f"new_{h}m"][n],
                waiting_people=waiting,
                wait_seconds=wait,
                remaining_capacity_people=left,
                congestion_level=level,
            )
            for road, seen, seconds in zip(
                item["entrances"], row["entrance_observations"], roads[f"travel_{h}m"]
            ):
                late, level = contract.calculate_delay(
                    seconds, seen["free_flow_seconds"]
                )
                road.update(
                    travel_seconds=seconds, delay_seconds=late, congestion_level=level
                )
    problem = contract.find_e_to_b_problem(result)
    if problem:
        raise ValueError(f"예측 출력 오류: {problem}")
    return result


def find_problem(given, rows):
    """B에 보내기 전 점검 (명세 7절). 문제가 없으면 None."""
    wrong = contract.find_e_to_b_problem(rows)
    if wrong:
        return wrong
    if {(r["show_id"], r["zone_id"], r["bucket_at"]) for r in given} != {
        (r["show_id"], r["zone_id"], r["as_of"]) for r in rows
    }:
        return "입력과 결과의 공연·구역·기준 분이 다릅니다"
    if any(
        r["valid_until"] != contract.shift_utc(r["as_of"], contract.VALID_S)
        for r in rows
    ):
        return "만료 시각이 기준 시각 + 120초가 아닙니다"
    return None
