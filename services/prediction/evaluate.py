"""기준선과 모델을 같은 정답으로 비교한다 (명세 8절의 표)."""

from prediction.model import TARGETS

NAMES = {"new": "신규 인원", "waiting": "미탑승 인원", "travel": "통과시간"}
AFTER_END = 10  # 공연 예정 종료 뒤 몇 분까지를 '종료 직후'로 볼지


def get_baseline_value(target, x):
    if target == "travel":
        return {m: x["observed_travel_seconds"] for m in (5, 10)}
    if target == "waiting":
        return {m: x["waiting_people"] for m in (5, 10)}
    recent = x["new_people_5m"]
    return {5: recent, 10: None if recent is None else recent * 2}


def calculate_mean(values):
    return round(sum(values) / len(values), 2) if values else None


def compare_with_baseline(rows, model, split):
    result = []
    rows = [r for r in rows if r["split"] == split]
    for target, kind in (("new", "zone"), ("waiting", "zone"), ("travel", "road")):
        part = [r for r in rows if r["kind"] == kind]
        found = getattr(model, kind)([r["x"] for r in part])
        for place in sorted({r["place"] for r in part}):
            for minutes in (5, 10):
                name = f"{target}_{minutes}m"
                items = [
                    (r, r["y"][name], get_baseline_value(target, r["x"])[minutes], p)
                    for r, p in zip(part, found[name])
                    if r["place"] == place and r["y"][name] is not None
                ]
                both = [i for i in items if i[2] is not None and i[3] is not None]
                # 종료 직후에 실제보다 적게 예측한 만큼의 평균
                after = [i for i in both if -AFTER_END < i[0]["minutes_to_end"] <= 0]
                result.append(
                    {
                        "target": NAMES[target],
                        "place": place,
                        "horizon_min": minutes,
                        "labels": len(items),
                        "common": len(both),
                        "baseline_mae": calculate_mean(
                            [abs(b - y) for _, y, b, _ in both]
                        ),
                        "model_mae": calculate_mean(
                            [abs(p - y) for _, y, _, p in both]
                        ),
                        "model_missing": (
                            round(sum(i[3] is None for i in items) / len(items), 4)
                            if items
                            else None
                        ),
                        "after_end": len(after),
                        "baseline_under": calculate_mean(
                            [max(0, y - b) for _, y, b, _ in after]
                        ),
                        "model_under": calculate_mean(
                            [max(0, y - p) for _, y, _, p in after]
                        ),
                    }
                )
    return result


def format_report(result, model, split, info):
    def show(value):
        return "미평가" if value is None else str(value)

    lines = [
        f"# 예측 비교 ({split})",
        "",
        f"- 모델: `{model.version}`",
        (
            f"- 자료: `{info['data']}`, 분할 기준: {info['split_basis']}, 공연 수:"
            f" {info['shows']}"
        ),
    ]
    if info.get("practice"):
        lines.append(
            "- **연습용 가상 자료로 만든 결과다. 실제 성능으로 보고하지 않는다.**"
        )
    lines += [
        "",
        (
            "신규·미탑승은 명, 통과시간은 초. 과소예측은 예정 종료 직후 10분에 실제보다"
            " 적게 예측한 평균이다."
        ),
        "",
        (
            "| 예측 대상 | 구역 또는 진입로 | 예측 시간 | 유효 정답 수 | 공통 평가 수 |"
            " 기준선 MAE | 모델 MAE | 모델 예측 누락률 | 종료 직후 기준선 과소 | 종료"
            " 직후 모델 과소 |"
        ),
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in result:
        missing = None if r["model_missing"] is None else f"{r['model_missing']:.1%}"
        lines.append(
            f"| {r['target']} | {r['place']} | {r['horizon_min']}분 | "
            + " | ".join(
                map(
                    show,
                    (
                        r["labels"],
                        r["common"],
                        r["baseline_mae"],
                        r["model_mae"],
                        missing,
                        r["baseline_under"],
                        r["model_under"],
                    ),
                )
            )
            + " |"
        )
    worse = [
        f"{r['target']} {r['place']} {r['horizon_min']}분"
        for r in result
        if r["common"] and r["model_mae"] > r["baseline_mae"]
    ]
    lines += [
        "",
        f"기준선보다 나빠진 항목: {', '.join(worse) or '없음'}",
        "",
        "목표별로 고른 방식:",
        "",
    ]
    lines += [f"- `{t}`: {model.info['choices'][t]['use']}" for t in TARGETS]
    return "\n".join(lines) + "\n"
