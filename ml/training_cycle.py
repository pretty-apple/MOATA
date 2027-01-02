"""후보 모델의 학습, 비교, 승격, 복귀. 운영 파일은 읽기만 하고 바꾸지 않는다.

python ml/training_cycle.py run DATA [--observations a.jsonl --game-map map.csv]
python ml/training_cycle.py status   --model event-end
python ml/training_cycle.py promote  --model event-end --version V --reason "..."
python ml/training_cycle.py rollback --model event-end --reason "..."

승격은 후보 저장소의 '승인된 버전' 표시만 옮긴다. 배포는 사람이 따로 한다.
run은 기존 train_event_end.py를 그대로 부르고, 비교는 그때 받은 정보와 운영의 종료 후보
필터로 다시 한다. 다른 모델은 register로 같은 저장소와 같은 승격 기준을 쓴다. 자세한
설명은 docs/training-cycle.md.
"""

import csv
import hashlib
import json
import math
import os
import re
import statistics
import sys
from argparse import ArgumentParser
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REGISTRY = REPO / "services/prediction/runs/training-cycle"  # 커밋되지 않는 폴더
END_MODEL = "event-end"
KST = timezone(timedelta(hours=9))
ALWAYS = datetime.max.replace(tzinfo=UTC)
MIN_GROUPS = {"fit": 30, "calibration": 20, "test": 30}  # 분할별 최소 경기(묶음) 수
MIN_GAIN = 0.01  # MAE나 적중률 하나는 기준보다 이 비율만큼 좋아야 한다
PRIORITY = {"OPERATOR": 2, "LICENSED": 1}


class Blocked(Exception):
    """검증을 통과하지 못해 승격하지 않는다."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()


def write_json(path, value):
    """쓰다가 멈춰도 앞 파일이 남도록 임시 파일을 만든 뒤 바꾼다."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    os.replace(temp, path)


def describe_inputs(paths):
    """파일 이름과 내용 해시. 개인 폴더 이름이 남지 않게 경로는 적지 않는다."""
    return [{"name": Path(p).name, "sha256": digest(Path(p).read_bytes())} for p in paths]


def read_end_pack(data):
    """운영의 event_end.checked()를 통과한 계수 dict. 쓸 수 없는 파일이면 ValueError."""
    services = str(REPO / "services")
    if services not in sys.path:
        sys.path.insert(0, services)
    from prediction.event_end import checked

    try:
        return checked(json.loads(data))
    except RecursionError:
        raise ValueError("MODEL_PACK") from None


def get_end_model_version(pack):
    """실시간 예측이 events[].end_model_version에 적는 값. 파일 바이트의 해시와 다르다.

    F와 같은 식이어야 G가 예측과 후보를 이을 수 있다. 한쪽만 바꾸지 않는다.
    """
    return digest(json.dumps(pack, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())


# 모델별 (운영 파일, 검사 함수). 평가 없이 비교 기준으로 등록할 수 있는 것은 이 파일뿐이다.
# 검사 함수는 파일 내용을 받아 쓸 수 없으면 ValueError를 낸다
DEPLOYED = {END_MODEL: (REPO / "services/prediction/event_pitch.json", read_end_pack)}


# ----- 후보 저장소 (모든 모델 공통) -----


def model_home(root, model):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", model):
        raise ValueError("MODEL_NAME")
    return Path(root) / model


def register(root, model, data, suffix, evaluation, inputs=(), notes=None):
    """후보를 저장하고 manifest를 돌려준다. 파일, 평가, 입력이 모두 같으면 같은 버전이다."""
    record = {"evaluation": evaluation, "inputs": list(inputs), "notes": notes or {}}
    sha = digest(data)
    version = f"{sha[:12]}-{digest(canonical(record))[:8]}"
    folder = model_home(root, model) / "versions" / version
    if folder.exists():
        return read_version(root, model, version)[0]
    temp = folder.with_name(f".{version}.tmp")
    temp.mkdir(parents=True, exist_ok=True)
    name = f"artifact{suffix}"
    (temp / name).write_bytes(data)
    write_json(temp / "manifest.json", {
        "schema_version": 1, "model": model, "version": version,
        "created_at": datetime.now(UTC).isoformat(),
        "artifact": {"file": name, "sha256": sha}, "record": record,
    })
    os.rename(temp, folder)
    return read_version(root, model, version)[0]


def read_version(root, model, version):
    """(manifest, 모델 파일 경로). 저장한 뒤 바뀐 파일이면 쓰지 않는다."""
    if not re.fullmatch(r"[0-9a-f]{12}-[0-9a-f]{8}", version):
        raise ValueError("VERSION_NAME")
    folder = model_home(root, model) / "versions" / version
    if not folder.is_dir():
        raise ValueError("VERSION_NOT_FOUND")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    path = folder / Path(manifest["artifact"]["file"]).name
    sha = digest(path.read_bytes())
    found = f"{sha[:12]}-{digest(canonical(manifest['record']))[:8]}"
    if sha != manifest["artifact"]["sha256"] or not found == version == manifest["version"]:
        raise ValueError("HASH_MISMATCH")
    return manifest, path


def read_state(root, model):
    """stack의 마지막이 지금 승인된 버전이고, 그 앞이 되돌아갈 버전이다."""
    path = model_home(root, model) / "active.json"
    if not path.exists():
        return {"stack": [], "log": []}
    return json.loads(path.read_text(encoding="utf-8"))


def write_state(root, model, stack, state, action, reason):
    entry = {"at": datetime.now(UTC).isoformat(), "action": action, "version": stack[-1],
             "reason": reason}
    write_json(model_home(root, model) / "active.json",
               {"stack": stack, "log": [*state["log"], entry]})


def active_sha(root, model):
    stack = read_state(root, model)["stack"]
    return read_version(root, model, stack[-1])[0]["artifact"]["sha256"] if stack else None


def describe_version(model, manifest, path):
    """명령 출력에 쓰는 버전과 해시. 경기 종료 모델은 실시간 예측과 잇는 값도 낸다."""
    out = {"version": manifest["version"], "sha256": manifest["artifact"]["sha256"]}
    if model == END_MODEL:
        out["end_model_version"] = get_end_model_version(json.loads(path.read_bytes()))
    return out


def adopt(root, model, reason):
    """운영 중인 파일을 비교 기준으로 처음 한 번 등록한다. 다른 파일은 받지 않는다."""
    if model not in DEPLOYED:
        raise ValueError("NO_DEPLOYED_FILE")
    state = read_state(root, model)
    if state["stack"]:
        raise ValueError("ALREADY_ADOPTED")
    path, check_file = DEPLOYED[model]
    data = path.read_bytes()
    check_file(data)  # 깨진 파일을 승인하면 파일을 고쳐도 되돌릴 버전이 없다
    manifest = register(root, model, data, path.suffix, None, notes={"origin": "ADOPTED"})
    write_state(root, model, [manifest["version"]], state, "ADOPT", reason)
    return manifest


def check(evaluation, active):
    """승격을 막는 이유 목록. 비어 있어야 승격할 수 있다. 읽을 수 없는 평가도 막는다."""
    if evaluation is None:
        return ["NO_EVALUATION"]
    try:
        return _check(evaluation, active)
    except (KeyError, TypeError, ValueError, AttributeError):
        return ["BAD_EVALUATION"]


def read_metric(m):
    """있을 수 없는 값(음수 MAE, 1을 넘는 적중률)이 좋은 성적으로 보이지 않게 막는다."""
    if any(type(m[k]) is not int or m[k] < 0 for k in ("n", "groups", "failed")):
        raise ValueError("COUNT")
    if m["groups"] > m["n"]:
        raise ValueError("COUNT")
    if m["n"]:
        for value, most in ((m["mae"], math.inf), (m["hit_rate"], 1)):
            if value is None and most == 1:  # 적중률을 쓰지 않는 모델
                continue
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= most:
                raise ValueError("RANGE")
    return m


def _check(evaluation, active):
    reasons = []
    if evaluation["baseline_sha256"] != active:
        reasons.append("STALE_BASELINE")  # 비교한 뒤 승인된 버전이 바뀌었다
    splits = {name: evaluation["splits"][name] for name in MIN_GROUPS}
    groups = [g for ids in splits.values() for g in ids]
    if len(groups) != len(set(groups)):
        reasons.append("SPLIT_OVERLAP")
    reasons += [f"TOO_FEW_{name.upper()}" for name, ids in splits.items()
                if len(ids) < MIN_GROUPS[name]]

    test_from = date.fromisoformat(evaluation["test_from"])
    through = evaluation["trained_through"]
    if date.fromisoformat(through["candidate"]) >= test_from:
        reasons.append("CANDIDATE_SAW_TEST")
    # 학습하지 않은 규칙 기준선은 null로 적는다
    if through["baseline"] is not None and date.fromisoformat(through["baseline"]) >= test_from:
        reasons.append("BASELINE_SAW_TEST")

    if "all" not in evaluation["gate"]:
        raise ValueError("GATE")
    better = False
    for name in evaluation["gate"]:
        old, new = (read_metric(evaluation["slices"][name][who])
                    for who in ("baseline", "candidate"))
        if max(old["groups"], new["groups"]) > len(set(splits["test"])):
            raise ValueError("COUNT")  # 시험 분할에 없는 묶음까지 세었다
        if new["failed"] > old["failed"]:
            reasons.append(f"{name}:MORE_FAILURES")  # 기준보다 예측을 못 하는 때가 많다
        if not new["n"] == old["n"] > 0 or new["groups"] != old["groups"]:
            reasons.append(f"{name}:NO_COMMON_SAMPLES")
            continue
        if new["groups"] < MIN_GROUPS["test"]:
            reasons.append(f"{name}:TOO_FEW_GROUPS")
        pairs = [("MAE", new["mae"], old["mae"])]
        if old["hit_rate"] is not None or new["hit_rate"] is not None:
            pairs.append(("HIT_RATE", -new["hit_rate"], -old["hit_rate"]))  # 작을수록 좋게 맞춘다
        for label, found, base in pairs:
            if found > base:
                reasons.append(f"{name}:{label}_WORSE")
            better |= found < base and base - found >= MIN_GAIN * abs(base)
    if not better:
        reasons.append("NO_IMPROVEMENT")
    return reasons


def promote(root, model, version, reason):
    """저장된 판정을 믿지 않고 지금 승인된 버전 기준으로 다시 검증한다."""
    manifest, path = read_version(root, model, version)
    reasons = check(manifest["record"]["evaluation"], active_sha(root, model))
    if reasons:
        raise Blocked(reasons)
    state = read_state(root, model)
    write_state(root, model, [*state["stack"], version], state, "PROMOTE", reason)
    return manifest, path


def rollback(root, model, reason, to=None):
    """승인된 적이 있는 앞 버전으로만 돌아간다. 지금 버전 파일이 깨졌어도 된다."""
    state = read_state(root, model)
    earlier = state["stack"][:-1]
    target = to or (earlier[-1] if earlier else None)
    if target not in earlier:
        raise ValueError("NO_PREVIOUS_VERSION")
    manifest, path = read_version(root, model, target)
    stack = earlier[:earlier.index(target) + 1]
    write_state(root, model, stack, state, "ROLLBACK", reason)
    return manifest, path


def get_status(root, model):
    state, versions = read_state(root, model), []
    try:
        active, problem = active_sha(root, model), None
    except (OSError, ValueError, KeyError) as e:
        active, problem = None, str(e)
    for folder in sorted((model_home(root, model) / "versions").glob("[0-9a-f]*")):
        try:
            manifest, path = read_version(root, model, folder.name)
        except (OSError, ValueError, KeyError) as e:
            versions.append({"version": folder.name, "error": str(e)})
            continue
        versions.append({
            **describe_version(model, manifest, path), "created_at": manifest["created_at"],
            "blocked_by": check(manifest["record"]["evaluation"], active),
        })
    return {"model": model, "active": state["stack"][-1] if state["stack"] else None,
            "active_error": problem, "stack": state["stack"], "versions": versions,
            "log": state["log"]}


# ----- 시각이 있는 실측 (관측 계약 v1 JSONL) -----


def parse_clock(text):
    at = datetime.fromisoformat(text)
    if at.utcoffset() is None:
        raise ValueError("CLOCK")
    return at.astimezone(UTC)


def parse_observation(r):
    texts = [r[k] for k in ("source", "source_event_id", "kind")]
    session = r["event_session_id"]
    if (
        r["schema_version"] != 1 or r["op"] not in ("UPSERT", "CANCEL")
        or type(r["revision"]) is not int or r["revision"] < 0
        or not all(isinstance(t, str) and t for t in texts)
        or not (session is None or isinstance(session, str) and session)
        or not isinstance(r["payload"], dict)
    ):
        raise ValueError("RECORD")
    return {
        **{k: r[k] for k in ("source", "source_event_id", "event_session_id", "kind",
                             "revision", "op", "payload")},
        "observed_at": None if r["observed_at"] is None else parse_clock(r["observed_at"]),
        "received_at": parse_clock(r["received_at"]),
    }


def read_observations(paths):
    """관측마다 모든 revision의 목록. 형식 오류와 충돌은 원문 없이 위치만 알린다."""
    found = {}
    for path in paths:
        with Path(path).open(encoding="utf-8") as f:
            for number, line in enumerate(f, 1):
                if not line.strip():
                    continue
                where = f"{Path(path).name}:{number}"
                try:
                    row = parse_observation(json.loads(line))
                except (KeyError, TypeError, ValueError):
                    raise ValueError(f"OBSERVATION_FORMAT {where}") from None
                seen = found.setdefault((row["source"], row["source_event_id"]), {})
                if any((o["event_session_id"], o["kind"]) != (row["event_session_id"], row["kind"])
                       for o in seen.values()):
                    raise ValueError(f"OBSERVATION_TARGET_CHANGED {where}")
                old = seen.get(row["revision"])
                if old is None:
                    seen[row["revision"]] = row
                elif {**old, "received_at": None} != {**row, "received_at": None}:
                    raise ValueError(f"OBSERVATION_CONFLICT {where}")
                else:  # 다시 받은 같은 내용이면 처음 받은 시각을 남긴다
                    old["received_at"] = min(old["received_at"], row["received_at"])
    return [[seen[n] for n in sorted(seen)] for seen in found.values()]


def read_game_map(path):
    """event_session_id,game_id CSV. 이름이 비슷하다고 짐작해 잇지 않는다."""
    with Path(path).open(encoding="utf-8-sig") as f:
        rows = [(r["event_session_id"], r["game_id"]) for r in csv.DictReader(f)]
    if any(not a or not b for a, b in rows) or any(
        len(set(column)) != len(rows) for column in zip(*rows)
    ):
        raise ValueError("GAME_MAP")
    return dict(rows)


def find_pitch(o, pitches, game_map, columns):
    """(경기, 투구 번호, 쓸 수 없는 이유). 번호와 경기 상태가 모두 같은 투구만 찾는다."""
    game, state = game_map.get(o["event_session_id"]), o["payload"]
    if o["kind"] != "PITCH":
        return game, None, "other_kind"
    if o["op"] == "CANCEL":
        return game, None, "cancelled"
    if o["observed_at"] is None:
        return game, None, "no_observed_at"
    if o["observed_at"] > o["received_at"]:
        return game, None, "observed_after_received"
    if game is None:
        return game, None, "not_in_game_map"
    if game not in pitches:
        return game, None, "game_without_label"
    seq, n = pitches[game], state.get("pitch_no")
    if type(n) is not int or not 1 <= n <= len(seq) or any(
        type(state.get(k)) is not int or state[k] != seq[n - 1][k] for k in columns
    ):
        return game, None, "state_mismatch"
    day = datetime.strptime(game[:8], "%Y%m%d").date()
    if (o["observed_at"].astimezone(KST).date() - day).days not in (0, 1):  # 자정 넘김
        return game, None, "date_mismatch"
    if seq[n - 1]["observed_at"] not in (None, o["observed_at"]):
        return game, None, "differs_from_pitch_file"
    return game, n, None


def see_time(entries, n, as_of):
    """as_of까지 받은 revision만으로 본 n번째 투구의 관측 시각. 그때 몰랐으면 None."""
    best = None
    for revisions in entries:
        known = [r for r in revisions if r["received_at"] <= as_of]
        latest = max(known, key=lambda r: r["revision"], default=None)
        if latest and latest["pitch_no"] == n:
            rank = (PRIORITY.get(latest["source"], 0), latest["observed_at"],
                    latest["received_at"], latest["source_event_id"])
            best = rank if best is None else max(best, rank)
    return best and best[1]


def get_first_receipt(entries, n):
    """n번째 투구를 처음 쓸 수 있게 된 수신 시각."""
    times = sorted(r["received_at"] for rows in entries for r in rows if r["pitch_no"] == n)
    return next((t for t in times if see_time(entries, n, t)), None)


def get_period(game):
    """(시작, 실제 종료). kbo_times.csv에 시간대가 있는 starts_at이 없으면 None."""
    start = game.get("starts_at")
    if not start:
        return None
    start = start.isoformat() if isinstance(start, datetime) else start
    start = parse_clock(start)
    return start, start + timedelta(minutes=float(game["duration_min"]))


def replay_times(games, pitches, observations, game_map, columns):
    """(시각을 붙인 투구, 경기·투구별 수신 이력, 쓴 수와 버린 이유별 수). 입력은 바꾸지 않는다.

    경기 중에 받은 시각이면 received_at을 함께 적고 그때 본 값을 쓴다. 받은 때를 모르거나
    경기가 끝난 뒤 받은 시각은 received_at이 None이고, 과거 원본이라 마지막 값을 쓴다.
    """
    counts, entries = Counter(), defaultdict(dict)
    for revisions in observations:
        rows = []
        for o in revisions:
            game, n, reason = find_pitch(o, pitches, game_map, columns)
            rows.append({**o, "pitch_no": n})
        if reason:  # 마지막 revision의 이유
            counts[reason] += 1
        for n in {r["pitch_no"] for r in rows} - {None}:
            entries[game].setdefault(n, []).append(rows)
    timed = {}
    for game, seq in pitches.items():
        period, timed[game] = get_period(games[game]), []
        for s in seq:
            n, at = s["pitch_no"], s["observed_at"]
            found = entries[game].get(n, [])
            received = get_first_receipt(found, n)
            if received and not (period and received <= period[1]):
                received = None
            seen = see_time(found, n, received or ALWAYS)
            counts["used"] += seen is not None
            counts["duplicate_pitch"] += max(0, sum(r[-1]["pitch_no"] == n for r in found) - 1)
            timed[game].append({**s, "observed_at": seen or at, "received_at": received})
    return timed, entries, {k: v for k, v in counts.items() if v or k == "used"}


def drop_late_times(seq):
    """뒤 투구보다 늦게 받은 시각은 그 투구를 볼 때 몰랐던 값이라 학습에서 뺀다."""
    result, soonest = [], None
    for s in reversed(seq):
        received = s["received_at"]
        late = received is not None and soonest is not None and received > soonest
        if received is not None:
            soonest = received if soonest is None else min(soonest, received)
        result.append({**s, "observed_at": None} if late else s)
    return result[::-1]


# ----- 경기 종료 모델 (#563 학습기) -----


def load_learner():
    """승격과 복귀는 numpy 없이 되도록 학습할 때만 읽는다."""
    folder = str(Path(__file__).resolve().parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import train_event_end

    return train_event_end


def split_games(games, cal_from, test_from):
    """학습기의 build()와 같은 날짜 기준. 경기 하나는 한쪽에만 들어간다."""
    if not datetime.strptime(cal_from, "%Y%m%d") < datetime.strptime(test_from, "%Y%m%d"):
        raise ValueError("SPLIT_DATES")
    return {
        "fit": sorted(k for k in games if k[:8] < cal_from),
        "calibration": sorted(k for k in games if cal_from <= k[:8] < test_from),
        "test": sorted(k for k in games if k[:8] >= test_from),
    }


def get_known_history(learner, seq, entries, state):
    """이 투구를 받은 때까지 이미 받은 최근 투구. 받은 때를 모르면 비어 있다."""
    if state["received_at"] is None:
        return []
    history = []
    for p in learner.recent(seq, state):
        at = see_time(entries.get(p["pitch_no"], []), p["pitch_no"], state["received_at"])
        if at:
            history.append({**p, "observed_at": at})
    return history


def is_live(game, state):
    """경기 중에 받은 것이 확인된 투구인가. 아니면 운영에서 예측했을 표본이 아니다."""
    period = get_period(game)  # received_at은 replay_times가 경기 종료 전일 때만 적는다
    return bool(period and state["received_at"] and period[0] <= state["observed_at"])


def measure_coverage(learner, games, timed, taught, entries, splits):
    """분할별 실제 투구 시각 보유율, 평가할 수 있는 경기 수, 속도를 구할 수 있는 경기 수."""
    result, bands = {}, Counter()
    for name, ids in splits.items():
        total = have = received = live = with_pace = 0
        for k in ids:
            total += len(timed[k])
            have += sum(s["observed_at"] is not None for s in timed[k])
            received += sum(s["received_at"] is not None for s in timed[k])
            live += any(is_live(games[k], s) for s in learner.first_halves(timed[k]))
            if name == "test":
                pairs = [(s, get_known_history(learner, timed[k], entries[k], s))
                         for s in learner.first_halves(timed[k]) if is_live(games[k], s)]
            else:
                seq = taught[k]
                sampled = seq[::4] if name == "fit" else learner.first_halves(seq)
                pairs = [(s, learner.recent(seq, s)) for s in sampled]
            paced = [s for s, history in pairs if learner.pace(history, s) is not None]
            with_pace += bool(paced)
            if name == "calibration":
                bands.update(learner.band(s) for s in paced)
        result[name] = {
            "games": len(ids), "pitches": total, "timed_pitches": have,
            "timed_rate": have / total if total else None, "received_in_game": received,
            "games_live": live, "games_with_pace": with_pace,
        }
    return result, sum(n >= learner.PACE_ERRORS for n in bands.values())


def find_gaps(learner, splits, coverage, paced_bands):
    """모자란 자료. blocks가 참이면 학습하지 않는다."""
    needs = [(f"{name}_games", len(splits[name]), least, True)
             for name, least in MIN_GROUPS.items()]
    needs += [
        # 모자라면 학습은 하지만 승격할 수 없다
        ("test_games_received_in_game", coverage["test"]["games_live"], MIN_GROUPS["test"], False),
        # 아래는 속도 계수에만 필요하다. 시험이 모자라면 속도 계수가 있는 후보는 승격할 수 없다
        ("fit_games_with_pitch_times", coverage["fit"]["games_with_pace"], learner.PACE_GAMES, False),
        ("calibration_innings_with_pitch_times", paced_bands, 9, False),
        ("test_games_with_pitch_times", coverage["test"]["games_with_pace"], MIN_GROUPS["test"], False),
    ]
    return [{"item": item, "have": have, "need": need, "blocks": blocks}
            for item, have, need, blocks in needs if have < need]


def summarize(learner, rows, names):
    """양쪽 모두 예측한 표본의 오차와 각자 예측하지 못한 수."""
    common = [r for r in rows if all(r["errors"][who] is not None for who in names)]
    groups, result = len({r["game"] for r in common}), {}
    for who in names:
        found = learner.score([r["errors"][who] for r in common])
        result[who] = {"n": found["n"], "groups": groups, "mae": found["mae_sec"],
                       "hit_rate": found["hit_300_rate"],
                       "failed": sum(r["errors"][who] is None for r in rows)}
    return result


def compare_end(learner, games, timed, entries, test, packs):
    """(묶음별 비교, 경기 중 수신이 확인되지 않아 뺀 표본 수). 오차는 초다.

    event_end.py처럼 그때까지 받은 투구로만 속도를 구하고, 관측 시각보다 늦은 종료 후보만
    쓴다. 남는 후보가 없으면 예측 실패다. unfiltered는 모든 표본을 필터 없이 계산한 참고값이다.
    """
    rows, unfiltered, not_live = [], [], 0
    for k in test:
        actual, period = float(games[k]["duration_min"]), get_period(games[k])
        for s in learner.first_halves(timed[k]):
            history = get_known_history(learner, timed[k], entries.get(k, {}), s)
            minutes = {who: learner.durations(pack, s, games[k]["stadium"], history)[0]
                       for who, pack in packs.items()}
            unfiltered.append({"game": k, "errors": {
                who: 60 * (statistics.median(m) - actual) for who, m in minutes.items()}})
            if not is_live(games[k], s):
                not_live += 1
                continue
            errors = {}
            for who, values in minutes.items():
                left = [(t - period[0]).total_seconds() / 60
                        for t in learner.ends_after(period[0], values, s["observed_at"])]
                errors[who] = 60 * (statistics.median(left) - actual) if left else None
            rows.append({"game": k, "errors": errors, "late": s["inning"] >= 8,
                         "jamsil": games[k]["stadium"] == "잠실",
                         "timed": learner.pace(history, s) is not None})
    return {
        "all": summarize(learner, rows, packs),
        "late": summarize(learner, [r for r in rows if r["late"]], packs),
        "late_jamsil": summarize(learner, [r for r in rows if r["late"] and r["jamsil"]], packs),
        "timed": summarize(learner, [r for r in rows if r["timed"]], packs),
        "unfiltered": summarize(learner, unfiltered, packs),
    }, not_live


def run_end(data, root, cal_from, test_from, observations=(), game_map=None):
    """한 번 학습해 후보로 저장하고 보고서를 돌려준다. 승격은 하지 않는다."""
    if bool(observations) != (game_map is not None):
        raise ValueError("OBSERVATIONS_NEED_GAME_MAP")
    data, learner = Path(data), load_learner()
    games, pitches = learner.load(data)
    timed, entries, used = replay_times(
        games, pitches, read_observations(observations),
        read_game_map(game_map) if observations else {}, learner.COLUMNS)
    splits = split_games(games, cal_from, test_from)
    taught = {k: drop_late_times(seq) for k, seq in timed.items()}
    coverage, paced_bands = measure_coverage(learner, games, timed, taught, entries, splits)
    gaps = find_gaps(learner, splits, coverage, paced_bands)
    notes = {"coverage": coverage, "observations": used if observations else None, "gaps": gaps}
    if any(g["blocks"] for g in gaps):
        return {"status": "INSUFFICIENT_DATA", **notes}

    # 시험 자료가 모자라도 학습은 바꾸지 않는다. 바꾸면 시험 정답이 계수에 영향을 준다
    current = DEPLOYED[END_MODEL][0].read_bytes()
    if not read_state(root, END_MODEL)["stack"]:
        adopt(root, END_MODEL, "운영 계수를 비교 기준으로 등록")
    base, base_path = read_version(root, END_MODEL, read_state(root, END_MODEL)["stack"][-1])
    baseline = read_end_pack(base_path.read_bytes())

    pack, learner_report = learner.build(games, taught, cal_from, test_from)
    # 학습기의 --out과 같은 형식이라 이 해시가 배포할 event_pitch.json의 해시와 같다
    text = json.dumps(pack, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    pack = read_end_pack(text)  # 운영에서 거부될 계수는 저장하지 않는다
    if any(learner_report[name] != len(ids) for name, ids in splits.items()):
        raise ValueError("SPLIT_MISMATCH")  # 학습기의 분할 방식이 바뀌었다
    slices, not_live = compare_end(learner, games, timed, entries, splits["test"],
                                   {"baseline": baseline, "candidate": pack})
    evaluation = {
        "unit": "sec", "hit": "|error| <= 300",
        "baseline_sha256": base["artifact"]["sha256"],
        "trained_through": {"candidate": pack["trained_through"],
                            "baseline": baseline["trained_through"]},
        "test_from": datetime.strptime(test_from, "%Y%m%d").date().isoformat(),
        "splits": splits, "gate": ["all", "late", *(["timed"] if "pace" in pack else [])],
        "slices": slices, "samples_not_live": not_live,
    }
    inputs = describe_inputs([
        data / "kbo_times.csv", data / "p2026.csv.gz", *observations,
        *([game_map] if game_map else []), learner.__file__,
        REPO / "services/prediction/event_end.py",
    ])
    manifest = register(root, END_MODEL, text.encode(), ".json", evaluation, inputs,
                        {**notes, "pace": "pace" in pack, "learner_report": learner_report,
                         "end_model_version": get_end_model_version(pack)})
    path = read_version(root, END_MODEL, manifest["version"])[1]
    reasons = check(evaluation, base["artifact"]["sha256"])
    return {
        "status": "BLOCKED" if reasons else "CANDIDATE_READY", "blocked_by": reasons,
        **describe_version(END_MODEL, manifest, path), "artifact": str(path),
        "compared_with": base["version"],
        "deployed_is_compared": digest(current) == base["artifact"]["sha256"],
        "pace": "pace" in pack, **notes, "samples_not_live": not_live, "slices": slices,
    }


# ----- 명령 -----


def main(argv=None):
    parser = ArgumentParser(description="후보 모델 학습과 승격 관리. 운영 파일은 바꾸지 않는다")
    parser.add_argument("--registry", type=Path, default=REGISTRY)
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("run", help="경기 종료 모델을 학습하고 비교한다")
    p.add_argument("data", type=Path)
    p.add_argument("--cal-from", default="20260801")
    p.add_argument("--test-from", default="20260827")
    p.add_argument("--observations", type=Path, nargs="+", default=[])
    p.add_argument("--game-map", type=Path)

    for name in ("status", "adopt", "register", "promote", "rollback"):
        p = commands.add_parser(name)
        p.add_argument("--model", required=True)
        if name == "register":
            p.add_argument("--artifact", type=Path, required=True)
            p.add_argument("--evaluation", type=Path, required=True)
            p.add_argument("--input", type=Path, nargs="*", default=[])
        if name == "promote":
            p.add_argument("--version", required=True)
        if name == "rollback":
            p.add_argument("--to")
        if name in ("adopt", "promote", "rollback"):
            p.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    root = args.registry

    try:
        if args.command == "run":
            out = run_end(args.data, root, args.cal_from, args.test_from, args.observations,
                          args.game_map)
        elif args.command == "status":
            out = get_status(root, args.model)
        elif args.command == "adopt":
            manifest = adopt(root, args.model, args.reason)
            out = {"status": "ADOPTED", "version": manifest["version"]}
        elif args.command == "register":
            if args.model == END_MODEL:
                raise ValueError("USE_RUN")  # 손으로 쓴 평가로 승격하지 않는다
            evaluation = json.loads(args.evaluation.read_text(encoding="utf-8"))
            manifest = register(root, args.model, args.artifact.read_bytes(), args.artifact.suffix,
                                evaluation, describe_inputs(args.input))
            reasons = check(evaluation, active_sha(root, args.model))
            out = {"status": "BLOCKED" if reasons else "CANDIDATE_READY", "blocked_by": reasons,
                   "version": manifest["version"], "sha256": manifest["artifact"]["sha256"]}
        else:
            if args.command == "promote":
                manifest, path = promote(root, args.model, args.version, args.reason)
            else:
                manifest, path = rollback(root, args.model, args.reason, args.to)
            out = {"status": "APPROVED", **describe_version(args.model, manifest, path),
                   "artifact": str(path), "deployed": False}
    except Blocked as e:
        out = {"status": "BLOCKED", "blocked_by": e.args[0]}
    except (OSError, ValueError, KeyError) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 3 if out.get("status") in ("BLOCKED", "INSUFFICIENT_DATA") else 0


if __name__ == "__main__":
    sys.exit(main())
