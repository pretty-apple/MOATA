import copy
import csv
import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
import training_cycle as tc

COLUMNS = ["inning", "bottom", "outs", "bases", "home", "away", "balls", "strikes"]


# ----- 승격 기준과 저장소 (numpy 없이 돈다) -----


def metric(mae, hit, n=100, groups=30, failed=0):
    return {"n": n, "groups": groups, "mae": mae, "hit_rate": hit, "failed": failed}


def evaluation(baseline=None, new=(500, 0.4), old=(600, 0.3)):
    pair = {"baseline": metric(*old), "candidate": metric(*new)}
    return {
        "unit": "sec", "baseline_sha256": baseline, "test_from": "2026-08-27",
        "trained_through": {"candidate": "2026-08-26", "baseline": "2026-08-26"},
        "splits": {"fit": [f"f{i}" for i in range(30)], "calibration": [f"c{i}" for i in range(20)],
                   "test": [f"t{i}" for i in range(30)]},
        "gate": ["all", "late"], "slices": {"all": pair, "late": copy.deepcopy(pair)},
    }


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def adopted(tmp_path, monkeypatch):
    root, deployed = tmp_path / "registry", tmp_path / "deployed.json"
    deployed.write_bytes(b"A")
    monkeypatch.setitem(tc.DEPLOYED, "demand", (deployed, bytes.decode))
    return root, tc.adopt(root, "demand", "처음")["version"]


def add(root, data, base):
    return tc.register(root, "demand", data, ".json", evaluation(sha(base)))["version"]


def test_good_candidate_passes():
    assert tc.check(evaluation(), None) == []
    no_hit = evaluation(new=(500, None), old=(600, None))  # 적중률이 없는 모델은 MAE만 본다
    assert tc.check(no_hit, None) == []


@pytest.mark.parametrize("change, reason", [
    (lambda e: e.update(baseline_sha256="다른 버전"), "STALE_BASELINE"),
    (lambda e: e["splits"]["test"].append("f0"), "SPLIT_OVERLAP"),
    (lambda e: e["splits"]["fit"].pop(), "TOO_FEW_FIT"),
    (lambda e: e["trained_through"].update(candidate="2026-08-27"), "CANDIDATE_SAW_TEST"),
    (lambda e: e["trained_through"].update(baseline="2026-09-30"), "BASELINE_SAW_TEST"),
    (lambda e: e["slices"]["late"].update(candidate=metric(601, 0.4)), "late:MAE_WORSE"),
    (lambda e: e["slices"]["all"].update(candidate=metric(500, 0.29)), "all:HIT_RATE_WORSE"),
    (lambda e: e["slices"]["all"].update(candidate=metric(500, 0.4, 99)), "all:NO_COMMON_SAMPLES"),
    (lambda e: e["slices"]["all"].update(candidate=metric(500, None)), "BAD_EVALUATION"),
    (lambda e: e["slices"]["all"].update(candidate=metric(float("nan"), 0.4)), "BAD_EVALUATION"),
    (lambda e: e.update(gate=["late"]), "BAD_EVALUATION"),
    (lambda e: e.pop("test_from"), "BAD_EVALUATION"),
    (lambda e: e["slices"]["all"].update(candidate=metric(500, 0.4, failed=1)), "all:MORE_FAILURES"),
    (lambda e: [m.update(groups=29) for m in e["slices"]["all"].values()], "all:TOO_FEW_GROUPS"),
    (lambda e: e["slices"]["all"]["candidate"].pop("failed"), "BAD_EVALUATION"),
])
def test_each_problem_blocks(change, reason):
    e = evaluation()
    change(e)
    assert tc.check(e, None) == [reason]


@pytest.mark.parametrize("new, old", [
    ((-1, 1.2), (12, 0.3)), ((-1, 0.4), (12, 0.3)), ((10, 1.2), (12, 0.3)), ((10, -0.1), (12, None)),
    ((10, 0.4), (float("inf"), 0.3)), ((10, 0.4), (12, -0.1)), ((True, 0.4), (12, 0.3)),
])
def test_impossible_metrics_are_refused(new, old):
    assert tc.check(evaluation(new=new, old=old), None) == ["BAD_EVALUATION"]


def test_groups_cannot_exceed_test_split():
    e = evaluation()
    for pair in e["slices"].values():
        for m in pair.values():
            m["groups"] = 31
    assert tc.check(e, None) == ["BAD_EVALUATION"]
    e = evaluation()
    e["splits"]["test"].pop()
    for pair in e["slices"].values():
        for m in pair.values():
            m["groups"] = 29
    assert tc.check(e, None) == ["TOO_FEW_TEST", "all:TOO_FEW_GROUPS", "late:TOO_FEW_GROUPS"]


def test_documented_first_registration_works():
    """docs/training-cycle.md의 예시에 묶음 ID만 채우면 등록할 수 있다."""
    text = (tc.REPO / "docs/training-cycle.md").read_text(encoding="utf-8")
    e = json.loads(text.split("```json\n")[1].split("```")[0])
    e["splits"] = evaluation()["splits"]
    assert tc.check(e, None) == []


def live_pack(**kw):
    return {**flat_pack(0), "trained_through": "2026-08-26", **kw}


def test_end_model_version_is_the_runtime_key():
    pack = live_pack(memo="잠실")
    text = json.dumps(pack, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert tc.get_end_model_version(pack) == sha(text.encode())
    # 파일의 들여쓰기와 키 순서가 달라도 같고, 계수가 다르면 다르다
    other = json.loads(json.dumps(dict(reversed(pack.items())), indent=2))
    assert tc.get_end_model_version(other) == tc.get_end_model_version(pack)
    assert tc.get_end_model_version({**pack, "bias": 1}) != tc.get_end_model_version(pack)


@pytest.mark.parametrize("broken", [b"{}", b"{", b"\xff", b"[]", b'{"bias": NaN}'])
def test_broken_deployed_file_is_not_adopted_and_can_be_retried(tmp_path, monkeypatch, broken):
    root, deployed = tmp_path / "r", tmp_path / "event_pitch.json"
    deployed.write_bytes(broken)
    monkeypatch.setitem(tc.DEPLOYED, "event-end", (deployed, tc.read_end_pack))
    command = ["--registry", str(root), "adopt", "--model", "event-end", "--reason", "처음"]
    assert tc.main(command) == 1
    assert not root.exists()
    deployed.write_text(json.dumps(live_pack()), encoding="utf-8")
    assert tc.main(command) == 0
    assert tc.active_sha(root, "event-end") == sha(deployed.read_bytes())


def test_only_deployed_file_can_be_adopted(tmp_path, monkeypatch):
    root, deployed = tmp_path / "r", tmp_path / "event_pitch.json"
    deployed.write_text(json.dumps(live_pack()), encoding="utf-8")
    monkeypatch.setitem(tc.DEPLOYED, "event-end", (deployed, tc.read_end_pack))
    command = ["--registry", str(root), "adopt", "--reason", "시도", "--model"]
    with pytest.raises(SystemExit):  # 막힌 후보 파일을 골라 넣을 방법이 없다
        tc.main([*command, "event-end", "--artifact", str(tmp_path / "blocked.json")])
    assert tc.main([*command, "demand"]) == 1  # 운영 파일을 모르는 모델
    assert not root.exists()
    assert tc.main([*command, "event-end"]) == 0
    assert tc.active_sha(root, "event-end") == sha(deployed.read_bytes())


def test_same_or_tiny_gain_is_not_improvement():
    for new in ((600, 0.3), (595, 0.3)):
        assert tc.check(evaluation(new=new), None) == ["NO_IMPROVEMENT"]
    assert tc.check(evaluation(new=(600, 0), old=(600, 0)), None) == ["NO_IMPROVEMENT"]
    assert tc.check(None, None) == ["NO_EVALUATION"]


def test_promote_then_rollback(adopted):
    root, a = adopted
    b = add(root, b"B", b"A")
    tc.promote(root, "demand", b, "검토함")
    c = add(root, b"C", b"B")
    tc.promote(root, "demand", c, "검토함")
    assert tc.get_status(root, "demand")["stack"] == [a, b, c]

    _, path = tc.rollback(root, "demand", "오차 증가")
    assert path.read_bytes() == b"B"
    with pytest.raises(ValueError, match="NO_PREVIOUS_VERSION"):
        tc.rollback(root, "demand", "승인된 적 없음", to=c)
    tc.rollback(root, "demand", "처음으로", to=a)
    with pytest.raises(ValueError, match="NO_PREVIOUS_VERSION"):
        tc.rollback(root, "demand", "더 없음")
    state = tc.read_state(root, "demand")
    assert state["stack"] == [a]
    assert [e["action"] for e in state["log"]] == ["ADOPT", "PROMOTE", "PROMOTE", "ROLLBACK", "ROLLBACK"]


def test_blocked_candidate_leaves_active_version(adopted):
    root, a = adopted
    worse = tc.register(root, "demand", b"B", ".json", evaluation(sha(b"A"), new=(700, 0.2)))
    with pytest.raises(tc.Blocked) as e:
        tc.promote(root, "demand", worse["version"], "시도")
    assert "all:MAE_WORSE" in e.value.args[0]
    assert tc.read_state(root, "demand")["stack"] == [a]


def test_candidate_compared_with_old_version_is_stale(adopted):
    root, _ = adopted
    b, c = add(root, b"B", b"A"), add(root, b"C", b"A")
    tc.promote(root, "demand", b, "먼저")
    with pytest.raises(tc.Blocked) as e:
        tc.promote(root, "demand", c, "B와 비교한 적이 없다")
    assert e.value.args[0] == ["STALE_BASELINE"]


def test_changed_files_are_refused(adopted):
    root, a = adopted
    b, c = add(root, b"B", b"A"), add(root, b"C", b"A")
    versions = root / "demand/versions"
    (versions / b / "artifact.json").write_bytes(b"X")
    manifest = json.loads((versions / c / "manifest.json").read_text(encoding="utf-8"))
    manifest["record"]["evaluation"]["slices"]["all"]["candidate"]["mae"] = 1
    (versions / c / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for version in (b, c):
        with pytest.raises(ValueError, match="HASH_MISMATCH"):
            tc.promote(root, "demand", version, "시도")
    rows = {v["version"]: v for v in tc.get_status(root, "demand")["versions"]}
    assert rows[b]["error"] == rows[c]["error"] == "HASH_MISMATCH"
    assert rows[a]["blocked_by"] == ["NO_EVALUATION"]


def test_rollback_works_when_active_file_is_broken(adopted):
    root, a = adopted
    b = add(root, b"B", b"A")
    tc.promote(root, "demand", b, "검토함")
    (root / "demand/versions" / b / "artifact.json").write_bytes(b"X")
    assert tc.get_status(root, "demand")["active_error"] == "HASH_MISMATCH"
    assert tc.rollback(root, "demand", "파일 깨짐")[0]["version"] == a


def test_same_content_is_same_version_and_names_are_checked(adopted):
    root, _ = adopted
    assert add(root, b"B", b"A") == add(root, b"B", b"A") != add(root, b"B", b"Z")
    with pytest.raises(ValueError, match="ALREADY_ADOPTED"):
        tc.adopt(root, "demand", "두 번째")
    with pytest.raises(ValueError, match="MODEL_NAME"):
        tc.register(root, "../demand", b"B", ".json", evaluation())
    with pytest.raises(ValueError, match="VERSION_NAME"):
        tc.read_version(root, "demand", "../../x")


def test_other_models_use_the_same_commands(tmp_path, capsys):
    artifact, report = tmp_path / "model.txt", tmp_path / "evaluation.json"
    artifact.write_bytes(b"M")
    report.write_text(json.dumps(evaluation()), encoding="utf-8")

    def call(*args):
        code = tc.main(["--registry", str(tmp_path / "r"), *map(str, args)])
        text = capsys.readouterr().out
        return code, json.loads(text) if text else None

    files = ("--artifact", artifact, "--evaluation", report)
    code, out = call("register", "--model", "demand", *files, "--input", report)
    assert (code, out["status"], out["sha256"]) == (0, "CANDIDATE_READY", sha(b"M"))
    code, done = call("promote", "--model", "demand", "--version", out["version"], "--reason", "검토함")
    assert (code, done["status"], done["deployed"]) == (0, "APPROVED", False)
    code, again = call("promote", "--model", "demand", "--version", out["version"], "--reason", "또")
    assert (code, again["blocked_by"]) == (3, ["STALE_BASELINE"])
    assert call("status", "--model", "demand")[1]["active"] == out["version"]
    assert call("rollback", "--model", "demand", "--reason", "앞 버전 없음")[0] == 1
    assert call("register", "--model", "event-end", *files)[0] == 1  # 평가를 손으로 넣지 못한다


# ----- 시각이 있는 실측 -----

AT = "2026-08-27T10:00:00+00:00"
STATE = dict.fromkeys(COLUMNS, 0) | {"inning": 1}


def observation(event_id="p1", **kw):
    return {"schema_version": 1, "source": "LICENSED", "source_event_id": event_id,
            "event_session_id": "E1", "kind": "PITCH", "revision": 0, "op": "UPSERT",
            "observed_at": AT, "received_at": "2026-08-27T10:00:05Z",
            "payload": {**STATE, "pitch_no": 1}, **kw}


def write_lines(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def attach(tmp_path, *rows, known=None):
    pitches = {"20260827A": [{**STATE, "pitch_no": n, "observed_at": known} for n in (1, 2)]}
    seen = tc.read_observations([write_lines(tmp_path / "o.jsonl", rows)])
    out, _, counts = tc.replay_times({"20260827A": {"duration_min": "180"}}, pitches, seen,
                                     {"E1": "20260827A", "E2": "20260828A"}, COLUMNS)
    assert all(s["observed_at"] == known for s in pitches["20260827A"])  # 입력은 그대로다
    return [s["observed_at"] for s in out["20260827A"]], counts


def test_recorded_time_is_attached(tmp_path):
    again = observation(received_at="2026-08-27T10:09:00Z", observed_at="2026-08-27T19:00:00+09:00")
    times, counts = attach(tmp_path, observation(), again, observation("s", kind="GAME_SCORE"))
    assert times == [datetime.fromisoformat(AT), None]
    assert counts == {"used": 1, "other_kind": 1}


@pytest.mark.parametrize("change, reason", [
    ({"observed_at": None}, "no_observed_at"),  # 수집 시각으로 채우지 않는다
    ({"observed_at": "2026-08-27T10:00:06Z"}, "observed_after_received"),
    ({"op": "CANCEL"}, "cancelled"),
    ({"event_session_id": "E9"}, "not_in_game_map"),
    ({"event_session_id": None}, "not_in_game_map"),
    ({"event_session_id": "E2"}, "game_without_label"),
    ({"payload": {**STATE, "pitch_no": 1, "outs": 1}}, "state_mismatch"),
    ({"payload": {**STATE, "pitch_no": 3}}, "state_mismatch"),
    ({"observed_at": "2026-08-25T10:00:00Z"}, "date_mismatch"),
])
def test_unusable_time_is_counted_not_used(tmp_path, change, reason):
    assert attach(tmp_path, observation(**change)) == ([None, None], {"used": 0, reason: 1})


def test_latest_revision_and_source_priority(tmp_path):
    later = "2026-08-27T10:00:03+00:00"
    times, _ = attach(tmp_path, observation(revision=1, observed_at=later), observation())
    assert times[0] == datetime.fromisoformat(later)
    times, _ = attach(tmp_path, observation(), observation(revision=1, op="CANCEL"))
    assert times[0] is None
    times, counts = attach(tmp_path, observation("o", source="OPERATOR"), observation(observed_at=later))
    assert times[0] == datetime.fromisoformat(AT) and counts == {"used": 1, "duplicate_pitch": 1}
    known = datetime.fromisoformat(later)
    times, counts = attach(tmp_path, observation(), known=known)
    assert times[0] == known and counts["differs_from_pitch_file"] == 1


@pytest.mark.parametrize("rows, code", [
    ([observation(), observation(payload={**STATE, "pitch_no": 2})], "OBSERVATION_CONFLICT o.jsonl:2"),
    ([observation(), observation(revision=1, event_session_id="E2")], "OBSERVATION_TARGET_CHANGED"),
    ([observation(observed_at="2026-08-27T10:00:00")], "OBSERVATION_FORMAT o.jsonl:1"),
    ([observation(revision=-1)], "OBSERVATION_FORMAT"),
    ([{}], "OBSERVATION_FORMAT"),
])
def test_bad_observation_file_stops(tmp_path, rows, code):
    with pytest.raises(ValueError, match=code):
        tc.read_observations([write_lines(tmp_path / "o.jsonl", rows)])


def test_game_map_is_one_to_one(tmp_path):
    path = tmp_path / "map.csv"
    path.write_text("event_session_id,game_id\nE1,G1\nE2,G1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="GAME_MAP"):
        tc.read_game_map(path)


# ----- 그때 알던 정보와 운영의 종료 후보 필터 -----

GAME = "20260827A"
FIRST = datetime(2026, 8, 27, 10, tzinfo=UTC)


@pytest.fixture
def learner():
    pytest.importorskip("numpy")
    return tc.load_learner()


def replay(tmp_path, *rows, minutes=170, count=10):
    """19시에 시작한 경기의 투구 count개. 모두 1회초 같은 상태다."""
    games = {GAME: {"duration_min": str(minutes), "stadium": "잠실", "starts_at": FIRST.isoformat()}}
    pitches = {GAME: [{**STATE, "pitch_no": n + 1, "observed_at": None} for n in range(count)]}
    seen = tc.read_observations([write_lines(tmp_path / "o.jsonl", rows)])
    timed, entries, _ = tc.replay_times(games, pitches, seen, {"E1": GAME}, COLUMNS)
    return games, timed, entries


def thrown(n, seconds, received=None, **kw):
    at = FIRST + timedelta(seconds=seconds)
    got = FIRST + timedelta(seconds=seconds if received is None else received)
    return observation(f"p{n}", observed_at=at.isoformat(), received_at=got.isoformat(),
                       payload={**STATE, "pitch_no": n}, **kw)


def test_late_receipt_does_not_enable_pace(learner, tmp_path):
    rows = [thrown(n, 30 * n) for n in range(1, 11)]

    def pace_at_tenth(*rows):
        _, timed, entries = replay(tmp_path, *rows)
        state = timed[GAME][9]
        history = tc.get_known_history(learner, timed[GAME], entries[GAME], state)
        return len(history), learner.pace(history, state), tc.drop_late_times(timed[GAME])

    assert pace_at_tenth(*rows)[:2] == (10, 30)
    late = thrown(1, 30, received=600)  # 10번째 투구는 300초에 받았다
    known, value, taught = pace_at_tenth(late, *rows[1:])
    assert (known, value) == (9, None)
    assert [s["observed_at"] is None for s in taught] == [True] + [False] * 9  # 학습에도 쓰지 않는다


def test_later_revision_is_not_seen_early(learner, tmp_path):
    rows = [thrown(n, 30 * n) for n in range(1, 11)]
    fixed = {**thrown(1, 15, received=600), "revision": 1}
    _, timed, entries = replay(tmp_path, *rows, fixed)
    history = tc.get_known_history(learner, timed[GAME], entries[GAME], timed[GAME][9])
    assert history[0]["observed_at"] == FIRST + timedelta(seconds=30)
    cancelled = {**thrown(1, 30, received=100), "revision": 1, "op": "CANCEL"}
    _, timed, entries = replay(tmp_path, *rows, cancelled)
    assert len(tc.get_known_history(learner, timed[GAME], entries[GAME], timed[GAME][9])) == 9


def test_time_received_after_game_is_not_live(learner, tmp_path):
    rows = [thrown(n, 30 * n, received=90000) for n in range(1, 11)]
    games, timed, entries = replay(tmp_path, *rows)
    state = timed[GAME][9]
    assert state["observed_at"] and state["received_at"] is None
    assert not tc.is_live(games[GAME], state)
    assert tc.get_known_history(learner, timed[GAME], entries[GAME], state) == []


def flat_pack(*ends):
    return {"bias": 0, "mean": [0] * 18, "coef": [0] * 18,
            "errors": {str(i): list(ends) for i in range(1, 10)}}


def compare(learner, tmp_path, candidate, at=165):
    games, timed, entries = replay(tmp_path, thrown(1, at * 60), count=1)
    return tc.compare_end(learner, games, timed, entries, [GAME],
                          {"baseline": flat_pack(180), "candidate": flat_pack(*candidate)})


def test_candidate_without_possible_end_is_a_failure(learner, tmp_path):
    slices, not_live = compare(learner, tmp_path, [164])
    assert not_live == 0
    assert slices["unfiltered"]["candidate"]["mae"] == 360 < slices["unfiltered"]["baseline"]["mae"]
    assert (slices["all"]["candidate"]["failed"], slices["all"]["baseline"]["failed"]) == (1, 0)
    assert slices["all"]["candidate"]["n"] == 0
    e = evaluation()
    e["slices"]["all"] = slices["all"]
    assert tc.check(e, None) == ["all:MORE_FAILURES", "all:NO_COMMON_SAMPLES"]


def test_ends_not_after_pitch_are_dropped(learner, tmp_path):
    slices, _ = compare(learner, tmp_path, [100, 165, 176])  # 165분은 관측 순간이라 뺀다
    assert slices["all"]["candidate"] == metric(360, 0, n=1, groups=1)
    assert compare(learner, tmp_path, [176], at=171)[1] == 1  # 종료 뒤의 관측 시각은 쓰지 않는다


# ----- 기존 학습기로 한 바퀴. 지어낸 경기라 성능 근거가 아니다 -----


@pytest.fixture
def world(tmp_path, monkeypatch):
    """경기 시간이 투구 간격에 비례하는 가상 경기 90개. 간격은 시각이 있어야 알 수 있다."""
    pytest.importorskip("numpy")
    days = ["20260401"] * 40 + ["20260801"] * 20 + ["20260827"] * 30
    data, observed, mapping = tmp_path / "data", [], []
    data.mkdir()
    with (data / "kbo_times.csv").open("w", encoding="utf-8", newline="") as times, \
            gzip.open(data / "p2026.csv.gz", "wt", encoding="utf-8", newline="") as pitches:
        games, rows = csv.writer(times), csv.writer(pitches)
        games.writerow(["game_id", "duration_min", "stadium", "status", "starts_at"])
        rows.writerow(["idd", "inn", "bot", "outs", "bases", "h", "a", "balls", "strikes"])
        for i, day in enumerate(days):
            sec, game = 20 + i % 7 * 3, f"{day}{i:02}"
            start = datetime.strptime(day, "%Y%m%d").replace(hour=9, tzinfo=UTC)
            games.writerow([game, sec * 6, "잠실", "", start.isoformat()])
            mapping.append(f"E{i},{game}\n")
            for n in range(108):
                state = [n // 12 + 1, n // 6 % 2, n % 6 // 2, 0, 0, 0, 0, 0]
                rows.writerow([game, *state])
                at = (start + timedelta(seconds=sec * n)).isoformat()
                observed.append(observation(
                    f"{i}-{n}", event_session_id=f"E{i}", observed_at=at, received_at=at,
                    payload={**dict(zip(COLUMNS, state)), "pitch_no": n + 1}))
    deployed = tmp_path / "event_pitch.json"
    deployed.write_text(json.dumps({
        "bias": 300, "mean": [0] * 18, "coef": [0] * 18, "trained_through": "2026-08-26",
        "errors": {str(i): [0] for i in range(1, 10)}}), encoding="utf-8")
    monkeypatch.setitem(tc.DEPLOYED, "event-end", (deployed, tc.read_end_pack))
    game_map =tmp_path / "map.csv"
    game_map.write_text("event_session_id,game_id\n" + "".join(mapping), encoding="utf-8")
    return {"data": data, "root": tmp_path / "registry", "deployed": deployed, "map": game_map,
            "observations": write_lines(tmp_path / "o.jsonl", observed)}


def run(world, timed=False, cal_from="20260801", test_from="20260827"):
    extra = {"observations": [world["observations"]], "game_map": world["map"]} if timed else {}
    return tc.run_end(world["data"], world["root"], cal_from, test_from, **extra)


def test_no_pitch_times_is_no_evidence_for_promotion(world):
    out = run(world)
    assert (out["status"], out["pace"]) == ("BLOCKED", False)
    assert {"all:NO_COMMON_SAMPLES", "late:NO_COMMON_SAMPLES"} <= set(out["blocked_by"])
    assert out["coverage"]["test"]["timed_rate"] == 0
    assert [g["have"] for g in out["gaps"]] == [0] * 4 and not any(g["blocks"] for g in out["gaps"])
    assert out["samples_not_live"] ==out["slices"]["unfiltered"]["candidate"]["n"] == 30 * 18
    assert out["slices"]["all"]["candidate"] == metric(None, None, n=0, groups=0)
    with pytest.raises(tc.Blocked):
        tc.promote(world["root"], "event-end", out["version"], "참고값만 좋다")


def test_run_registers_candidate_without_touching_deployed_file(world):
    before = world["deployed"].read_bytes()
    out = run(world, timed=True)
    assert (out["status"], out["deployed_is_compared"]) == ("CANDIDATE_READY", True)
    assert world["deployed"].read_bytes() == before
    status = tc.get_status(world["root"], "event-end")
    assert status["active"] == out["compared_with"] != out["version"]  # 저절로 승격되지 않는다

    manifest, path = tc.read_version(world["root"], "event-end", out["version"])
    record = manifest["record"]
    assert sha(path.read_bytes()) == out["sha256"]
    key = tc.get_end_model_version(json.loads(path.read_bytes()))  # 배포한 파일을 읽은 F가 적을 값
    rows = {v["version"]: v for v in status["versions"]}
    assert out["end_model_version"] == record["notes"]["end_model_version"] == key != out["sha256"]
    assert rows[out["version"]]["end_model_version"] == key
    assert rows[status["active"]]["end_model_version"] == tc.get_end_model_version(json.loads(before))
    assert {i["name"] for i in record["inputs"]} == {
        "kbo_times.csv", "p2026.csv.gz", "o.jsonl", "map.csv", "train_event_end.py", "event_end.py"}
    assert {k: len(v) for k, v in record["evaluation"]["splits"].items()} == {
        "fit": 40, "calibration": 20, "test": 30}
    assert run(world, timed=True)["version"] == out["version"]

    tc.promote(world["root"], "event-end", out["version"], "검토함")
    assert world["deployed"].read_bytes() == before
    again = run(world, timed=True)
    assert again["blocked_by"] == ["NO_IMPROVEMENT"]  # 승인된 버전과 같은 계수
    assert not again["deployed_is_compared"]


def test_recorded_times_teach_pace(world):
    plain, timed = run(world), run(world, timed=True)
    assert timed["pace"] and timed["observations"] == {"used": 90 * 108}
    assert timed["coverage"]["fit"]["timed_rate"] == 1
    assert timed["version"] != plain["version"]
    manifest, _ = tc.read_version(world["root"], "event-end", timed["version"])
    assert manifest["record"]["evaluation"]["gate"] == ["all", "late", "timed"]
    found = timed["slices"]["timed"]["candidate"]
    assert (found["n"], found["groups"]) == (30 * 16, 30)  # 1회는 앞선 투구가 10개가 안 된다
    assert found["mae"] < plain["slices"]["unfiltered"]["candidate"]["mae"]


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_pitches_received_after_game_are_no_evidence(world):
    """경기 뒤에 한꺼번에 받은 시각은 학습에는 쓰지만 승격 근거는 아니다."""
    rows = read_lines(world["observations"])
    write_lines(world["observations"], [{**r, "received_at": "2026-12-01T00:00:00Z"} for r in rows])
    out = run(world, timed=True)
    assert (out["status"], out["pace"]) == ("BLOCKED", True)
    assert {f"{name}:NO_COMMON_SAMPLES" for name in ("all", "late", "timed")} <= set(out["blocked_by"])
    assert out["coverage"]["fit"]["games_with_pace"] == 40
    test = out["coverage"]["test"]
    assert (test["timed_rate"], test["received_in_game"], test["games_live"]) == (1, 0, 0)
    assert out["samples_not_live"] == 30 * 18
    with pytest.raises(tc.Blocked):
        tc.promote(world["root"], "event-end", out["version"], "경기 뒤 자료")


def test_test_labels_do_not_change_what_is_learned(world):
    """마지막 시험 경기의 투구를 212분에 받았다. 정답이 210분인지 215분인지는 계수와 무관하다."""
    late = (datetime(2026, 8, 27, 9, tzinfo=UTC) + timedelta(minutes=212)).isoformat()
    write_lines(world["observations"], [
        {**r, "received_at": late} if r["event_session_id"] == "E89" else r
        for r in read_lines(world["observations"])])
    short = run(world, timed=True)
    times = world["data"] / "kbo_times.csv"
    text = times.read_text(encoding="utf-8")
    assert "2026082789,210," in text
    times.write_text(text.replace("2026082789,210,", "2026082789,215,"), encoding="utf-8")
    long = run(world, timed=True)

    assert [o["coverage"]["test"]["games_with_pace"] for o in (short, long)] == [29, 30]
    assert short["pace"] and long["pace"]
    assert short["sha256"] == long["sha256"]
    assert {"all:TOO_FEW_GROUPS", "timed:TOO_FEW_GROUPS"} <= set(short["blocked_by"])  # 승격만 막는다
    assert not any("TOO_FEW" in reason for reason in long["blocked_by"])


def test_run_recovers_after_broken_deployed_file(world):
    good = world["deployed"].read_bytes()
    world["deployed"].write_bytes(b"{}")
    with pytest.raises(ValueError, match="MODEL_PACK"):
        run(world, timed=True)
    assert tc.read_state(world["root"], "event-end")["stack"] == []
    world["deployed"].write_bytes(good)
    assert run(world, timed=True)["status"] == "CANDIDATE_READY"


def test_too_few_games_are_reported_and_nothing_is_saved(world):
    out = run(world, test_from="20260901")
    assert out["status"] == "INSUFFICIENT_DATA"
    assert out["gaps"][0] == {"item": "test_games", "have": 0, "need": 30, "blocks": True}
    assert not world["root"].exists()


def test_baseline_that_saw_test_games_blocks(world):
    pack = json.loads(world["deployed"].read_text(encoding="utf-8"))
    world["deployed"].write_text(json.dumps({**pack, "trained_through": "2026-08-27"}), encoding="utf-8")
    assert run(world, timed=True)["blocked_by"] == ["BASELINE_SAW_TEST"]


def test_run_checks_arguments(world):
    with pytest.raises(ValueError, match="OBSERVATIONS_NEED_GAME_MAP"):
        tc.run_end(world["data"], world["root"], "20260801", "20260827",
                   observations=[world["observations"]])
    with pytest.raises(ValueError, match="SPLIT_DATES"):
        run(world, cal_from="20260827")
