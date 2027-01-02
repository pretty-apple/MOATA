"""예측 이력과 실제 결과를 대조해 정확도를 낸다. 표준 라이브러리만 쓴다.

    python ml/forecast_evaluation.py 입력.json             # 실제 자료
    python ml/forecast_evaluation.py 입력.json --example   # 예제 자료. 성능 근거로 쓰지 않는다

입력 JSON (시각은 모두 시간대가 있는 ISO 8601):
  dataset           REAL 또는 EXAMPLE. 아래 네 목록의 모든 줄에 source(REAL, EXAMPLE, SYNTHETIC)가 있어야 한다
  model             version, game_ids(학습에 쓴 경기), data_until(학습 자료의 마지막 시각)
  origins           {event_venue_id: [격자]}
  events            event_id, game_id, event_venue_id, actual_end_at, end_basis
  end_forecasts     event_id, model_version, as_of, issued_at, status, predicted_end_at, method
  demand_forecasts  공용 표 demand_forecasts의 열 + rows(demand_forecast_rows의 열)
  actuals           game_id, event_venue_id, start_at, origin, exits, taxi_people,
                    parties([{first_call_id, first_requested_at, size}]), basis({exits, taxi_people, parties})
  basis는 MEASURED(실측) 또는 ESTIMATED(추정)이고 둘을 합산하지 않는다. 모르는 실제값은 null로 둔다.
  예측의 observed_until, received_until(입력의 마지막 관측·수신 시각)은 선택이고, 없으면 미확인으로 센다.

actuals에 있는 칸이 평가 범위다. 결측률은 1분 발행을 기준으로 미발행과 미상(UNKNOWN)을 나눠 센다.
*_by_game은 경기마다 평균을 낸 뒤 다시 평균한 값이다. 표본이 없으면 NOT_EVALUATED와 null이다.
"""

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
STEP = 5 * MINUTE
INTERVALS = 3
HIT_SECONDS = 300
BASES = ("MEASURED", "ESTIMATED")
PHASES = ("OVER_20", "LEAD_10_20", "UNDER_10")
METRICS = {"exits": "exits", "taxi_people": "taxi_people", "party_teams": "parties", "party_people": "parties"}


def need(ok, code):
    if not ok:
        raise ValueError(code)


def when(text):
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("TIME_INVALID") from None
    need(value.tzinfo is not None, "TIME_NOT_AWARE")
    return value.astimezone(timezone.utc)


def count(value):
    need(type(value) is int and value >= 0, "COUNT_INVALID")
    return value


def party_size(party):
    need(type(party["size"]) is int and 1 <= party["size"] <= 4, "PARTY_INVALID")
    return party["size"]


def unique(items, key, code):
    result = {key(item): item for item in items}
    need(len(result) == len(items), code)
    return result


def first_start(as_of):
    """as_of + 10분을 5분 경계로 올림. 정각은 그대로."""
    earliest = as_of + 10 * MINUTE
    return earliest + (EPOCH - earliest) % STEP


# 입력 검사


def check_game_id(value):
    """123이나 "123 "이 "123"과 섞이면 학습에 쓴 경기를 놓치므로 앞뒤 공백 없는 문자열만 받는다."""
    need(isinstance(value, str) and value and value == value.strip(), "INPUT_INVALID")


def check_model(model):
    """대조할 줄이 하나도 없어도 모델 정보는 온전해야 한다."""
    need(isinstance(model["version"], str) and model["version"], "INPUT_INVALID")
    need(isinstance(model["game_ids"], list), "INPUT_INVALID")
    for game_id in model["game_ids"]:
        check_game_id(game_id)
    when(model["data_until"])


def read_event(raw, model):
    check_game_id(raw["game_id"])
    need(raw["game_id"] not in model["game_ids"], "GAME_IN_TRAINING")
    end = raw["actual_end_at"]
    need(end is None or raw["end_basis"] in BASES, "BASIS_INVALID")
    return {**raw, "actual_end_at": when(end) if end is not None else None}


def read_forecast(raw, model):
    forecast = {**raw, "as_of": when(raw["as_of"]), "issued_at": when(raw["issued_at"])}
    need(raw["status"] in ("OK", "UNKNOWN"), "STATUS_INVALID")
    need(raw["model_version"] == model["version"], "MODEL_VERSION_MIXED")
    need(forecast["as_of"] <= forecast["issued_at"], "ISSUED_BEFORE_AS_OF")
    need(when(model["data_until"]) <= forecast["as_of"], "TRAINING_FROM_FUTURE")
    inputs = [raw.get("observed_until"), raw.get("received_until")]
    need(all(when(t) <= forecast["as_of"] for t in inputs if t is not None), "INPUT_FROM_FUTURE")
    forecast["verified"] = None not in inputs
    return forecast


def read_end_forecast(raw, model, events):
    forecast = read_forecast(raw, model)
    need(raw["event_id"] in events, "EVENT_UNKNOWN")
    end = raw["predicted_end_at"]
    need((end is not None) == (raw["status"] == "OK"), "STATUS_INVALID")
    need(end is None or isinstance(raw["method"], str), "METHOD_INVALID")
    return {**forecast, "predicted_end_at": when(end) if end is not None else None}


def read_row(raw, party_ids):
    need(raw["status"] in ("OK", "UNKNOWN"), "STATUS_INVALID")
    if raw["status"] == "UNKNOWN":
        need(raw["exits"] is raw["taxi_people"] is raw["parties"] is None, "UNKNOWN_HAS_VALUE")
        return None
    sizes = [party_size(party) for party in raw["parties"]]
    for party in raw["parties"]:
        need(party["id"] not in party_ids, "PARTY_DUPLICATE")
        party_ids.add(party["id"])
    return {
        "exits": count(raw["exits"]),
        "taxi_people": count(raw["taxi_people"]),
        "party_teams": len(sizes),
        "party_people": sum(sizes),
    }


def read_demand_forecast(raw, model, origins, party_ids):
    forecast = read_forecast(raw, model)
    first = first_start(forecast["as_of"])
    rows = unique(raw["rows"], lambda r: (when(r["start_at"]), r["origin"]), "ROW_DUPLICATE")
    grid = origins[raw["event_venue_id"]] if raw["status"] == "OK" else []
    need(set(rows) == {(first + i * STEP, o) for i in range(INTERVALS) for o in grid}, "ROWS_INCOMPLETE")
    return {**forecast, "first": first, "rows": {key: read_row(row, party_ids) for key, row in rows.items()}}


def read_actual(raw, origins, games, call_ids):
    check_game_id(raw["game_id"])
    start = when(raw["start_at"])
    need(not (start - EPOCH) % STEP, "START_NOT_ALIGNED")
    need(raw["origin"] in origins[raw["event_venue_id"]], "ORIGIN_UNKNOWN")
    need((raw["game_id"], raw["event_venue_id"]) in games, "GAME_UNKNOWN")
    for field in ("exits", "taxi_people", "parties"):
        need(raw[field] is None or raw["basis"][field] in BASES, "BASIS_INVALID")
    for field in ("exits", "taxi_people"):
        need(raw[field] is None or count(raw[field]) >= 0, "COUNT_INVALID")
    parties = raw["parties"]
    if parties is not None:
        for party in parties:
            need(party["first_call_id"] not in call_ids, "PARTY_DUPLICATE")
            call_ids.add(party["first_call_id"])
        parties = [(when(party["first_requested_at"]), party_size(party)) for party in parties]
    return {**raw, "start_at": start, "parties": parties}


def read(raw, example):
    need(raw["dataset"] in ("REAL", "EXAMPLE"), "DATASET_INVALID")
    real = raw["dataset"] == "REAL"
    need(real != example, "EXAMPLE_MODE_MISMATCH")
    for section in ("events", "end_forecasts", "demand_forecasts", "actuals"):
        for record in raw[section]:
            need(record["source"] in ("REAL", "EXAMPLE", "SYNTHETIC"), "SOURCE_INVALID")
            need((record["source"] == "REAL") == real, "SOURCE_MIXED")
            need(not (real and record.get("replay_id")), "SOURCE_MIXED")

    model, origins = raw["model"], raw["origins"]
    check_model(model)
    events = unique([read_event(e, model) for e in raw["events"]], lambda e: e["event_id"], "EVENT_DUPLICATE")
    ends = [read_end_forecast(f, model, events) for f in raw["end_forecasts"]]
    unique(ends, lambda f: (f["event_id"], f["as_of"]), "FORECAST_DUPLICATE")
    party_ids, call_ids = set(), set()
    demand = [read_demand_forecast(f, model, origins, party_ids) for f in raw["demand_forecasts"]]
    unique(demand, lambda f: f["forecast_id"], "FORECAST_DUPLICATE")
    unique(demand, lambda f: (f["event_venue_id"], f["as_of"]), "FORECAST_DUPLICATE")
    games = {(e["game_id"], e["event_venue_id"]) for e in events.values()}
    actuals = [read_actual(a, origins, games, call_ids) for a in raw["actuals"]]
    cells = unique(actuals, lambda a: (a["event_venue_id"], a["start_at"], a["origin"]), "ACTUAL_DUPLICATE")
    return events, ends, demand, cells


# 집계


def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else None


def score(samples, hit_within=None):
    """samples는 (경기, 예측 - 실제) 목록."""
    games = defaultdict(list)
    for game, error in samples:
        games[game].append(error)
    result = {
        "status": "EVALUATED" if samples else "NOT_EVALUATED",
        "samples": len(samples),
        "games": len(games),
    }
    measures = {"mae": abs, "bias": float}
    if hit_within is not None:
        measures["hit_rate"] = lambda error: abs(error) <= hit_within
    for name, measure in measures.items():
        result[name] = mean(measure(error) for _, error in samples)
        result[name + "_by_game"] = mean(mean(map(measure, errors)) for errors in games.values())
    return result


def slots(found, size):
    """found는 (1분 칸 번호, 값이 있는지) 목록. 한 칸에 하나라도 값이 있으면 결측이 아니다."""
    issued = {slot for slot, _ in found}
    valued = {slot for slot, ok in found if ok}
    return Counter(expected=size, unissued=size - len(issued), unknown=len(issued) - len(valued))


def coverage(total):
    missing = total["unissued"] + total["unknown"]
    return {
        "expected": total["expected"],
        "unissued": total["unissued"],
        "unknown": total["unknown"],
        "missing_rate": missing / total["expected"] if total["expected"] else None,
    }


def phase_of(forecast, end):
    """실제 종료를 안 뒤에 나누는 구간. 10분과 20분 정각은 LEAD_10_20에 든다."""
    if forecast["issued_at"] >= end:
        return "AFTER_END"
    lead = end - forecast["as_of"]
    if lead > 20 * MINUTE:
        return "OVER_20"
    return "LEAD_10_20" if lead >= 10 * MINUTE else "UNDER_10"


def evaluate_ends(events, forecasts):
    by_event = defaultdict(list)
    for forecast in forecasts:
        by_event[forecast["event_id"]].append(forecast)
    report = {"events_without_actual": sum(e["actual_end_at"] is None for e in events.values())}
    for basis in BASES:
        samples, methods, total, after_end = defaultdict(list), defaultdict(list), Counter(), 0
        for event_id, event in events.items():
            end = event["actual_end_at"]
            if end is None or event["end_basis"] != basis:
                continue
            found = []
            for forecast in by_event[event_id]:
                phase, ok = phase_of(forecast, end), forecast["status"] == "OK"
                if phase == "AFTER_END":
                    after_end += 1
                    continue
                if phase == "LEAD_10_20":
                    found.append((min((end - forecast["as_of"]) // MINUTE - 10, 9), ok))
                if ok:
                    sample = (event["game_id"], (forecast["predicted_end_at"] - end).total_seconds())
                    samples[phase].append(sample)
                    if phase == "LEAD_10_20":
                        methods[forecast["method"]].append(sample)
            total.update(slots(found, 10))
        report[basis] = {phase: score(samples[phase], HIT_SECONDS) for phase in PHASES}
        report[basis]["ALL"] = score([s for phase in PHASES for s in samples[phase]], HIT_SECONDS)
        report[basis]["LEAD_10_20"].update(coverage(total))
        report[basis]["LEAD_10_20"]["by_method"] = {m: score(s, HIT_SECONDS) for m, s in sorted(methods.items())}
        report[basis]["after_end_excluded"] = after_end
    return report


def actual_value(actual, metric, as_of):
    """신규 팀은 as_of 뒤에 처음 호출한 팀만이다. as_of까지의 호출은 예측에서 이미 빠져 있다."""
    if METRICS[metric] != "parties":
        return actual[metric]
    sizes = [size for requested_at, size in actual["parties"] if requested_at > as_of]
    return len(sizes) if metric == "party_teams" else sum(sizes)


def evaluate_demand(forecasts, cells):
    by_first = defaultdict(list)
    for forecast in forecasts:
        by_first[forecast["event_venue_id"], forecast["first"]].append(forecast)
    samples, totals, without_actual = defaultdict(list), defaultdict(Counter), Counter()
    for (venue, start, origin), actual in cells.items():
        for metric, field in METRICS.items():
            if actual[field] is None:
                without_actual[metric] += 1
                continue
            for interval in range(INTERVALS):
                first, found, errors = start - interval * STEP, [], []
                for forecast in by_first.get((venue, first), []):
                    if forecast["issued_at"] >= start:
                        continue  # 구간이 시작된 뒤에 나온 예측은 미발행과 같다
                    row = forecast["rows"].get((start, origin))
                    found.append(((first - 10 * MINUTE - forecast["as_of"]) // MINUTE, row is not None))
                    if row is not None:
                        error = row[metric] - actual_value(actual, metric, forecast["as_of"])
                        errors.append((actual["game_id"], error))
                for o in ("ALL", origin):
                    for i in ("ALL", str(interval + 1)):
                        key = (actual["basis"][field], metric, o, i)
                        samples[key] += errors
                        totals[key].update(slots(found, STEP // MINUTE))

    def node(*key):
        return {**score(samples[key]), **coverage(totals[key])}

    origins = ["ALL"] + sorted({origin for _, _, origin in cells})
    intervals = ["ALL"] + [str(i + 1) for i in range(INTERVALS)]
    report = {
        basis: {m: {o: {i: node(basis, m, o, i) for i in intervals} for o in origins} for m in METRICS}
        for basis in BASES
    }
    report["cells_without_actual"] = {metric: without_actual[metric] for metric in METRICS}
    report["forecast_rows_outside_actuals"] = sum(
        (forecast["event_venue_id"], *key) not in cells for forecast in forecasts for key in forecast["rows"]
    )
    return report


def evaluate(raw, example=False):
    try:
        events, ends, demand, cells = read(raw, example)
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError("INPUT_INVALID") from error
    return {
        "dataset": raw["dataset"],
        "performance_evidence": raw["dataset"] == "REAL",
        "model_version": raw["model"]["version"],
        "input_time_unverified": sum(not forecast["verified"] for forecast in ends + demand),
        "end": evaluate_ends(events, ends),
        "demand": evaluate_demand(demand, cells),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="예측과 실제 결과를 대조한다")
    parser.add_argument("input")
    parser.add_argument("--example", action="store_true", help="예제·합성 자료만 받는다")
    args = parser.parse_args(argv)
    try:
        with open(args.input, encoding="utf-8") as file:
            report = evaluate(json.load(file), args.example)
    except (OSError, ValueError) as error:
        print(f"평가 중단: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
