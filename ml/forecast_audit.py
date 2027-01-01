"""운영 예측 이력을 실제 결과와 이어 모델별 정확도와 발행 상태를 낸다. 설명은 docs/forecast-audit.md.

    python ml/forecast_audit.py 평가정보.json --db        # 운영 DB를 읽기 전용으로 조회
    python ml/forecast_audit.py 입력.json                 # DB에서 뽑아 둔 실제 자료
    python ml/forecast_audit.py 입력.json --example       # 예제 자료. 성능 근거로 쓰지 않는다

정확도 계산과 입력 검사는 forecast_evaluation.py(#567)가 한다. 이 파일은 자료를 잇고 모델마다 나눠 넘긴다.
모르는 실제값은 null로 두고 0으로 바꾸지 않는다. 키, DB 주소, 호출 원문은 출력하지 않는다.
끝난 상태: 0 정상, 1 평가하지 못한 모델이 있음, 2 중단.
"""

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from ipaddress import ip_address
from pathlib import Path

from forecast_evaluation import (
    BASES, EPOCH, INTERVALS, METRICS, MINUTE, STEP, evaluate, first_start, need, unique, when,
)

TTL_SECONDS = 120  # 이보다 늦게 나온 예측은 나오자마자 만료다
LOCAL_HOSTS = ("localhost", "postgres", "host.docker.internal")  # postgres는 docker-compose.yml의 이름
PRIORITY = {"OPERATOR": 2, "LICENSED": 1}
UNTRAINED = ("SCHEDULE", "CONFIRMED")  # 학습하지 않는 종료 시각 방식이라 학습 정보가 없다
CHECK_ONLY = "AUDIT-INPUT-CHECK"  # 실측 검사에만 쓰는 이름. 평가기가 빈 버전을 받지 않는다. 결과에는 나오지 않는다
FROM_DATABASE = ("evaluated_at", "demand_forecasts", "runs", "outcomes", "input_times")

SESSIONS = """select s.event_session_id::text as event_id, s.event_venue_id::text as event_venue_id,
    s.replay_id::text as replay_id from event_sessions s where s.event_session_id::text = any(%s)"""
SCOPE = "f.event_venue_id::text = any(%s) and f.as_of >= %s and f.as_of < %s"
# 재생(시연) 중에 나온 예측은 실제 행사를 예측한 것이 아니다
HEADERS = f"""select f.forecast_id::text as forecast_id, f.event_venue_id::text as event_venue_id, f.model_version,
    f.as_of, f.issued_at, f.status,
    (select min(p.replay_id::text) from event_replays p where p.event_venue_id = f.event_venue_id
        and p.created_at <= f.as_of and (p.ended_at is null or p.ended_at > f.as_of)) as replay_id
    from demand_forecasts f where {SCOPE} order by f.as_of, f.issued_at, f.forecast_id"""
ROWS = f"""select f.forecast_id::text as forecast_id, r.start_at, r.origin, r.status, r.exits, r.taxi_people, r.parties
    from demand_forecast_rows r join demand_forecasts f on f.forecast_id = r.forecast_id
    where {SCOPE} order by r.start_at, r.origin"""
RUNS = f"""select p.forecast_id, p.as_of, p.model_version, p.events, p.inputs, p.elapsed_ms
    from prediction_runs p join demand_forecasts f on f.forecast_id::text = p.forecast_id where {SCOPE}"""
INPUT_TIMES = f"""select o.source, o.source_event_id, o.revision, o.observed_at, o.received_at, o.ingested_at
    from prediction_observations o join (
        select distinct i->>'source' as source, i->>'source_event_id' as source_event_id, (i->>'revision')::bigint as revision
        from prediction_runs p join demand_forecasts f on f.forecast_id::text = p.forecast_id
        cross join lateral jsonb_array_elements(p.inputs) i where {SCOPE}
    ) used using (source, source_event_id, revision)"""


# 실제 결과 잇기


def rank(record):
    source = PRIORITY.get(record["source"], 0)
    return source, when(record["observed_at"]), when(record["received_at"]), record["source_event_id"]


def settle_events(raw, now):
    """END 관측에서 실제 종료를 붙인다. 없거나 믿을 수 없거나 취소된 행사는 null로 둔다."""
    unique(raw["outcomes"], lambda r: (r["source"], r["source_event_id"]), "OBSERVATION_DUPLICATE")
    found = defaultdict(list)
    for record in raw["outcomes"]:
        need(max(when(record["observed_at"]), when(record["received_at"])) <= now, "OBSERVATION_FROM_FUTURE")
        if record["op"] == "UPSERT":
            found[record["event_session_id"], record["kind"]].append(record)
    events, stats = [], Counter(cancelled=0, end_records_rejected=0)
    for event in raw["events"]:
        need("actual_end_at" not in event, "END_NOT_FROM_OBSERVATION")
        ends = []
        for record in found[event["event_id"], "END"]:
            end = record["payload"].get("confirmed_end_at")
            if end is not None and when(end) <= when(record["observed_at"]):
                ends.append(record)
            else:
                stats["end_records_rejected"] += 1  # 관측한 때보다 뒤의 종료는 실제 종료가 아니다
        # 관객수만 담은 SHOW는 상태를 바꾸지 않는다
        shows = [r for r in found[event["event_id"], "SHOW"] if r["payload"].get("status")]
        cancelled = bool(shows) and max(shows, key=rank)["payload"]["status"] == "CANCELLED"
        stats["cancelled"] += cancelled
        end = max(ends, key=rank)["payload"]["confirmed_end_at"] if ends and not cancelled else None
        events.append({**event, "actual_end_at": end, "end_basis": "MEASURED" if end else None})
    return events, stats


def input_key(item):
    return item["source"], item["source_event_id"], item["revision"]


def read_input_times(raw):
    """{관측 키: (관측 시각 또는 None, 수신 시각, 저장 시각)}."""
    return {
        key: (t["observed_at"] and when(t["observed_at"]), when(t["received_at"]), when(t["ingested_at"]))
        for key, t in unique(raw["input_times"], input_key, "INPUT_TIME_DUPLICATE").items()
    }


def check_inputs(headers, runs, times):
    """({예측: 평가기에 넘길 마지막 입력 시각}, 미래 입력을 쓴 예측, 찾지 못한 입력 수).

    확인하지 못한 입력이 있으면 평가기가 '미확인'으로 세도록 비운다. 그래도 미래 입력이 하나라도
    확인되면 그 시각을 넘겨 평가기가 거절하게 한다.
    """
    limits, future, lost = {}, set(), 0
    for header in headers:
        name, run = header["forecast_id"], runs.get(header["forecast_id"])
        if run is None:
            continue
        used = [times.get(input_key(i)) for i in run["inputs"]]
        lost += used.count(None)
        observed = [t[0] for t in used if t and t[0]]
        arrived = [max(t[1:]) for t in used if t]
        if any(t > when(header["as_of"]) for t in observed + arrived):
            future.add(name)
        known = name in future or (used and len(observed) == len(used))
        limits[name] = {
            "observed_until": max(observed).isoformat() if known and observed else None,
            "received_until": max(arrived).isoformat() if known and arrived else None,
        }
    return limits, future, lost


def is_cancelled(row):
    """행사가 취소되어 종료 시각을 내지 않은 기록. 예측하지 못한 것과 다르다."""
    return row["status"] == "CANCELLED" and row["predicted_end_at"] is None


def read_end_forecasts(headers, runs, limits, event_ids):
    """실행 이력의 종료 예측을 {모델 버전: [평가기 입력]}으로 바꾼다. 취소 기록은 채점하지 않는다.

    같은 행사·시각·모델이 여러 번 나오면 먼저 발행한 것만 쓴다.
    """
    result, seen = defaultdict(list), set()
    names = (
        "forecasts_without_run", "events_not_mapped", "cancelled_forecasts", "model_version_missing", "duplicates_skipped",
    )
    stats = Counter(dict.fromkeys(names, 0))
    for header in sorted(headers, key=lambda h: (when(h["issued_at"]), h["forecast_id"])):
        run = runs.get(header["forecast_id"])
        if run is None:
            stats["forecasts_without_run"] += 1
            continue
        for row in run["events"]:
            version, key = row.get("end_model_version"), (row["event_id"], when(header["as_of"]))
            if row["event_id"] not in event_ids:
                stats["events_not_mapped"] += 1
            elif is_cancelled(row):
                stats["cancelled_forecasts"] += 1
            elif version is None:
                stats["model_version_missing"] += 1
            elif (version, *key) in seen:
                stats["duplicates_skipped"] += 1
            else:
                seen.add((version, *key))
                result[version].append({
                    "source": header["source"], "event_id": row["event_id"], "model_version": version,
                    "as_of": header["as_of"], "issued_at": header["issued_at"],
                    "status": row["status"], "method": row["method"], "predicted_end_at": row["predicted_end_at"],
                    **limits[header["forecast_id"]],
                })
    return result, stats


# 모델별 정확도


def pick(node, unit=""):
    return {**{k: node[k] for k in ("status", "samples", "games")}, "mae" + unit: node["mae"], "bias" + unit: node["bias"]}


def summarize_end(report):
    result = {"events_without_actual": report["events_without_actual"]}
    for basis in BASES:
        result[basis] = {
            phase: {**pick(report[basis][phase], "_seconds"), "within_5min_rate": report[basis][phase]["hit_rate"]}
            for phase in ("LEAD_10_20", "ALL")
        }
        result[basis]["after_end_excluded"] = report[basis]["after_end_excluded"]
    return result


def summarize_demand(report):
    result = {k: report[k] for k in ("cells_without_actual", "forecast_rows_outside_actuals")}
    for basis in BASES:
        result[basis] = {
            metric: {
                **pick(report[basis][metric]["ALL"]["ALL"]),
                "by_origin": {o: pick(node["ALL"]) for o, node in report[basis][metric].items() if o != "ALL"},
            }
            for metric in METRICS
        }
    return result


def select_targets(raw, events, kind, forecasts):
    """(이 모델이 예측한 행사, 이 모델이 예측한 구간의 실측).

    예측하지 않은 경기까지 넘기면, 그 경기로 학습했다는 이유로 평가기가 모델 전체를 거절한다.
    """
    if kind == "end":
        ids = {f["event_id"] for f in forecasts}
        return [e for e in events if e["event_id"] in ids], []
    starts = {
        (f["event_venue_id"], first_start(when(f["as_of"])) + i * STEP) for f in forecasts for i in range(INTERVALS)
    }
    actuals = [a for a in raw["actuals"] if (a["event_venue_id"], when(a["start_at"])) in starts]
    games = {(a["game_id"], a["event_venue_id"]) for a in actuals}
    return [e for e in events if (e["game_id"], e["event_venue_id"]) in games], actuals


def measured_samples(kind, result):
    if result["status"] != "ACCEPTED":
        return 0
    measured = result["MEASURED"]
    return measured["ALL"]["samples"] if kind == "end" else sum(measured[m]["samples"] for m in METRICS)


def check_actuals(raw, events, example):
    """어느 모델의 구간에도 들지 않는 실측의 오류까지 잡도록, 예측 없이 한 번 검사한다."""
    evaluate({
        "dataset": raw["dataset"], "model": {"version": CHECK_ONLY, "game_ids": [], "data_until": EPOCH.isoformat()},
        "origins": raw["origins"], "events": events, "end_forecasts": [], "demand_forecasts": [], "actuals": raw["actuals"],
    }, example)


def evaluate_model(raw, events, kind, version, forecasts, example, full):
    """평가기는 한 번에 한 모델만 받는다. 한 모델이 거절돼도 나머지는 계속 평가한다."""
    model = raw["models"].get(version)
    if model is None and kind == "end" and version in UNTRAINED:
        model = {"game_ids": [], "data_until": EPOCH.isoformat()}
    if model is None:
        return {"status": "MODEL_META_MISSING", "forecasts": len(forecasts)}
    targets, actuals = select_targets(raw, events, kind, forecasts)
    given = {
        "dataset": raw["dataset"], "model": {**model, "version": version}, "origins": raw["origins"], "events": targets,
        "end_forecasts": forecasts if kind == "end" else [],
        "demand_forecasts": forecasts if kind == "demand" else [],
        "actuals": actuals,
    }
    try:
        report = evaluate(given, example)
    except ValueError as error:
        return {"status": "REJECTED", "reason": str(error), "forecasts": len(forecasts)}
    summarize = summarize_end if kind == "end" else summarize_demand
    return {
        "status": "ACCEPTED", "forecasts": len(forecasts), "input_time_unverified": report["input_time_unverified"],
        **summarize(report[kind]), **({"report": report[kind]} if full else {}),
    }


# 발행 상태


def read_plans(raw, events):
    """{행사: 예측이 나왔어야 할 분}. until은 들어가지 않는다."""
    slots = {event_id: set() for event_id in events}
    for plan in raw["expected_runs"]:
        start, until = when(plan["from"]), when(plan["until"])
        need(plan["event_id"] in events, "EVENT_UNKNOWN")
        need(start < until and not (start - EPOCH) % MINUTE and not (until - EPOCH) % MINUTE, "PLAN_INVALID")
        slots[plan["event_id"]].update(start + i * MINUTE for i in range((until - start) // MINUTE))
    return slots


def spread(values):
    values = sorted(values)
    return {
        "samples": len(values),
        "p95": values[-(-95 * len(values) // 100) - 1] if values else None,
        "max": values[-1] if values else None,
    }


def quality(header):
    need(header["status"] in ("OK", "UNKNOWN"), "STATUS_INVALID")
    if header["status"] == "UNKNOWN":
        return 0
    return 1 if any(row["status"] == "UNKNOWN" for row in header["rows"]) else 2


def find_gaps(missing):
    gaps = []
    for venue, slot in sorted(missing):
        last = gaps[-1] if gaps else None
        if last and last["event_venue_id"] == venue and last["from"] + last["minutes"] * MINUTE == slot:
            last["minutes"] += 1
        else:
            gaps.append({"event_venue_id": venue, "from": slot, "minutes": 1})
    return [{**gap, "from": gap["from"].isoformat()} for gap in gaps]


def rate(part, total):
    return part / total if total else None


def collection_delay(runs, times, now):
    """예측에 쓴 관측이 들어오기까지 걸린 시간. 여러 번 쓴 관측도 한 번만 센다.

    평가 시각 뒤에 수신하거나 저장한 것은 그때 알 수 없던 값이라 세지 않는다.
    """
    used = [times[key] for key in {input_key(i) for run in runs.values() for i in run["inputs"]} if key in times]
    return {
        "observed_to_received": spread([(t[1] - t[0]).total_seconds() for t in used if t[0] and t[1] <= now]),
        "received_to_stored": spread([(t[2] - t[1]).total_seconds() for t in used if max(t[1:]) <= now]),
    }


def monitor(headers, runs, events, slots, times, now, late_seconds):
    late = timedelta(seconds=late_seconds)
    issued = defaultdict(list)
    for header in headers:
        as_of = when(header["as_of"])
        issued[header["event_venue_id"], as_of - (as_of - EPOCH) % MINUTE].append(header)

    planned = {(events[e]["event_venue_id"], slot) for e, found in slots.items() for slot in found}
    due = {key for key in planned if key[1] + late <= now}  # 아직 기다릴 때인 분은 누락이 아니다
    missing = due - set(issued)
    best = Counter(max(map(quality, issued[key])) for key in due - missing)
    delays = [(when(h["issued_at"]) - when(h["as_of"])).total_seconds() for h in headers]

    ends = {}
    for event_id, found in slots.items():
        venue, total = events[event_id]["event_venue_id"], Counter()
        for slot in found:
            if (venue, slot) not in due:
                continue
            total["expected"] += 1
            if (venue, slot) in missing:
                total["unissued"] += 1
                continue
            rows = [
                row for h in issued[venue, slot] if h["forecast_id"] in runs
                for row in runs[h["forecast_id"]]["events"] if row["event_id"] == event_id
            ]
            if not rows:
                total["not_recorded"] += 1
            elif all(row["predicted_end_at"] is None for row in rows):
                total["cancelled" if any(map(is_cancelled, rows)) else "unknown"] += 1
        lost = total["unissued"] + total["not_recorded"] + total["unknown"]
        names = ("expected", "cancelled", "unissued", "not_recorded", "unknown")
        # 취소를 알린 분은 종료 시각을 낼 필요가 없었으므로 분모에서도 뺀다
        ends[event_id] = {**{k: total[k] for k in names}, "missing_rate": rate(lost, total["expected"] - total["cancelled"])}
    return {
        "runs": {
            "expected": len(due), "not_due": len(planned - due), "unissued": len(missing),
            "unknown": best[0], "partly_unknown": best[1],
            "missing_rate": rate(len(missing) + best[0], len(due)),
            "outside_plan": sum(len(found) for key, found in issued.items() if key not in planned),
            "gaps": find_gaps(missing),
        },
        "end_by_event": ends,
        "issue_delay_seconds": {**spread(delays), "late_over": late_seconds, "late": sum(d > late_seconds for d in delays)},
        "collection_delay_seconds": collection_delay(runs, times, now),
        "elapsed_ms": spread([run["elapsed_ms"] for run in runs.values()]),
    }


# 전체


def audit(raw, example=False, late_seconds=TTL_SECONDS, full=False):
    need(raw["dataset"] in ("REAL", "EXAMPLE"), "DATASET_INVALID")
    real, now = raw["dataset"] == "REAL", when(raw["evaluated_at"])
    need(real != example, "EXAMPLE_MODE_MISMATCH")
    for section in ("events", "demand_forecasts", "actuals"):
        for record in raw[section]:
            need((record["source"] == "REAL") == real, "SOURCE_MIXED")
    need(not (real and any(r.get("replay_id") for r in raw["events"] + raw["actuals"])), "SOURCE_MIXED")
    for actual in raw["actuals"]:
        known = [when(actual["start_at"]) + STEP, *(when(p["first_requested_at"]) for p in actual["parties"] or [])]
        need(max(known) <= now, "ACTUAL_FROM_FUTURE")

    headers = raw["demand_forecasts"]
    by_id = unique(headers, lambda h: h["forecast_id"], "FORECAST_DUPLICATE")
    runs = unique(raw["runs"], lambda r: r["forecast_id"], "RUN_DUPLICATE")
    for run in runs.values():
        header = by_id.get(run["forecast_id"])
        need(header is not None, "RUN_WITHOUT_FORECAST")
        same = when(run["as_of"]) == when(header["as_of"]) and run["model_version"] == header["model_version"]
        need(same, "RUN_MISMATCH")

    # 평가 시각에는 아직 없던 예측이다
    issued = [h for h in headers if max(when(h["as_of"]), when(h["issued_at"])) <= now]
    runs = {h["forecast_id"]: runs[h["forecast_id"]] for h in issued if h["forecast_id"] in runs}

    settled, outcome_stats = settle_events(raw, now)
    events = unique(settled, lambda e: e["event_id"], "EVENT_DUPLICATE")
    check_actuals(raw, settled, example)
    # 재생 중의 예측도 워커가 돈 기록이라 발행 상태에는 세고, 정확도에서만 뺀다
    usable, times = [h for h in issued if not h.get("replay_id")], read_input_times(raw)
    limits, future, lost = check_inputs(usable, runs, times)
    ends, link_stats = read_end_forecasts(usable, runs, limits, events)
    demand = defaultdict(list)
    for header in usable:
        # 호출의 시각은 이력에 없으므로 관측이 모두 정상이어도 '확인됨'으로 넘기지 않는다
        found = limits[header["forecast_id"]] if header["forecast_id"] in future else {}
        demand[header["model_version"]].append({**header, **found})

    def score(kind, groups):
        return {v: evaluate_model(raw, settled, kind, v, groups[v], example, full) for v in sorted(groups)}

    warnings = raw.get("warnings", [])
    end_models, demand_models = score("end", ends), score("demand", demand)
    samples = sum(measured_samples("end", m) for m in end_models.values())
    samples += sum(measured_samples("demand", m) for m in demand_models.values())
    return {
        "dataset": raw["dataset"],
        "performance_evidence": real and not warnings and samples > 0,
        "measured_samples": samples,
        "warnings": warnings,
        "evaluated_at": now.isoformat(),
        "end_models": end_models,
        "demand_models": demand_models,
        "monitoring": monitor(issued, runs, events, read_plans(raw, events), times, now, late_seconds),
        "links": {
            **link_stats, **outcome_stats,
            "inputs_not_found": lost,
            "forecasts_with_future_input": len(future),
            "issued_after_evaluation": len(headers) - len(issued),
            "replay_forecasts_excluded": len(issued) - len(usable),
        },
    }


# DB


def plain(row):
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()}


def read_database(meta, query, latest, now):
    """평가 정보에 DB의 예측, 실행 이력, 관측을 채운다.

    query(sql, 값)은 dict 목록을, latest(행사)는 now까지 유효한 관측 목록을 돌려준다.
    """
    need(meta["dataset"] == "REAL", "DATABASE_NEEDS_REAL")
    need(not set(FROM_DATABASE) & set(meta), "META_HAS_DATABASE_FIELDS")
    need(meta["events"] and meta["expected_runs"], "PLAN_INVALID")
    sessions = {s["event_id"]: s for s in query(SESSIONS, ([e["event_id"] for e in meta["events"]],))}
    events = []
    for event in meta["events"]:
        session = sessions.get(event["event_id"])
        need(session is not None, "EVENT_UNKNOWN")
        need(session["event_venue_id"] == event["event_venue_id"], "EVENT_VENUE_MISMATCH")
        events.append({**event, "replay_id": session["replay_id"]})
    scope = (
        sorted({e["event_venue_id"] for e in events}),
        min(when(p["from"]) for p in meta["expected_runs"]),
        max(when(p["until"]) for p in meta["expected_runs"]),
    )
    rows = defaultdict(list)
    for row in map(plain, query(ROWS, scope)):
        rows[row.pop("forecast_id")].append(row)
    return {
        **meta,
        "evaluated_at": now.isoformat(),
        "events": events,
        "demand_forecasts": [
            {**plain(h), "source": "REAL", "rows": rows[h["forecast_id"]]} for h in query(HEADERS, scope)
        ],
        "runs": [plain(r) for r in query(RUNS, scope)],
        "outcomes": [r for e in events for r in latest(e["event_id"]) if r["kind"] in ("END", "SHOW")],
        "input_times": [plain(t) for t in query(INPUT_TIMES, scope)],
    }


def is_local(host, address):
    """실제로 접속한 곳이 이 컴퓨터인지. 비었거나 경로면 유닉스 소켓이다."""
    if not host or host[0] in "/@" or host.lower() in LOCAL_HOSTS:
        return True
    try:
        found = ip_address(address or host)
    except ValueError:
        return False
    return found.is_loopback or found.is_unspecified


def load_database(meta):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))
    try:
        import psycopg
        from core.config import database_url
        from prediction.observations import latest
        from psycopg.rows import dict_row
    except ImportError as error:
        raise ValueError(f"DATABASE_MODULE_MISSING {error.name}") from None
    try:
        with psycopg.connect(database_url(), connect_timeout=5) as conn:
            local = is_local(conn.info.host, conn.info.hostaddr)
            # 모든 조회가 같은 순간을 보게 한다
            conn.isolation_level, conn.read_only = psycopg.IsolationLevel.REPEATABLE_READ, True
            conn.execute("set local statement_timeout = '30s'")
            now = conn.execute("select now()").fetchone()[0]

            def query(sql, values):
                return conn.cursor(row_factory=dict_row).execute(sql, values).fetchall()

            raw = read_database(meta, query, lambda event_id: latest(conn, event_id, now), now)
    except psycopg.Error as error:
        # 오류 본문에는 DB 주소나 값이 들어 있을 수 있다
        raise ValueError(f"DATABASE_ERROR {type(error).__name__}") from None
    # 로컬 DB에는 fake_calls.py로 지어낸 호출이 있을 수 있다
    return {**raw, "warnings": meta.get("warnings", []) + (["LOCAL_DATABASE"] if local else [])}


def main(argv=None):
    parser = argparse.ArgumentParser(description="운영 예측의 모델별 정확도와 발행 상태를 낸다")
    parser.add_argument("input")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--db", action="store_true", help="예측과 종료 관측을 DB에서 읽는다")
    mode.add_argument("--example", action="store_true", help="예제·합성 자료만 받는다")
    parser.add_argument("--late-seconds", type=int, default=TTL_SECONDS, help="이보다 늦은 발행을 지연으로 센다")
    parser.add_argument("--full", action="store_true", help="평가기의 전체 결과도 넣는다")
    args = parser.parse_args(argv)
    try:
        need(args.late_seconds >= 0, "LATE_SECONDS_INVALID")
        with open(args.input, encoding="utf-8") as file:
            raw = json.load(file)
        report = audit(load_database(raw) if args.db else raw, args.example, args.late_seconds, args.full)
    except (OSError, ValueError) as error:
        print(f"감사 중단: {error}", file=sys.stderr)
        return 2
    except (AttributeError, KeyError, TypeError) as error:
        print(f"감사 중단: INPUT_INVALID {type(error).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    models = [*report["end_models"].values(), *report["demand_models"].values()]
    return 0 if all(m["status"] == "ACCEPTED" for m in models) else 1


if __name__ == "__main__":
    sys.exit(main())
