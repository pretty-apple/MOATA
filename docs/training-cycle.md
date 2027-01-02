# 후보 모델 학습, 승격, 복귀

`ml/training_cycle.py`는 기존 학습기 `ml/train_event_end.py`를 그대로 불러 후보를 만들고, 지금 승인된 버전과 비교한다. **운영 파일 `services/prediction/event_pitch.json`은 읽기만 한다.** 승격해도 배포되지 않는다.

## 실행

저장소 루트에서 실행한다. 학습에는 `numpy`가 필요하다(`services/prediction/requirements.txt`). 승격, 복귀, 조회에는 필요 없다.

```bash
# 1. 학습과 비교. DATA에는 kbo_times.csv와 p2026.csv.gz가 있어야 한다
python ml/training_cycle.py run DATA
python ml/training_cycle.py run DATA --observations pitches.jsonl --game-map game_map.csv

# 2. 후보와 막힌 이유 보기
python ml/training_cycle.py status --model event-end

# 3. 사람이 확인한 뒤 승격, 문제가 있으면 복귀
python ml/training_cycle.py promote --model event-end --version VERSION --reason "비교표 확인"
python ml/training_cycle.py rollback --model event-end --reason "실측 오차 증가"
python ml/training_cycle.py rollback --model event-end --to VERSION --reason "..."

# 시험
python -m pytest -q ml/test_training_cycle.py
```

| 종료 코드 | 뜻 |
|---|---|
| 0 | 성공. `run`은 승격할 수 있는 후보가 나왔다 |
| 1 | 입력이나 파일 오류 |
| 2 | 명령을 잘못 썼다 |
| 3 | 검증에서 막혔거나(`BLOCKED`) 자료가 모자란다(`INSUFFICIENT_DATA`) |

처음 `run`할 때 승인된 버전이 없으면 운영 계수를 비교 기준으로 등록한다. 운영 계수가 깨졌으면 아무것도 등록하지 않고 `MODEL_PACK`으로 끝난다. 파일을 고치고 다시 실행한다. 배포는 승격 결과의 `artifact` 파일로 별도 PR을 만들어서 한다. 복귀도 표시만 되돌리므로 배포된 파일은 따로 되돌린다. `run` 결과의 `deployed_is_compared`가 `false`이면 운영 파일과 승인된 버전이 다르다.

## 나누는 기준과 비교

경기 날짜로 나누므로 한 경기가 두 쪽에 들어가지 않는다. 날짜는 `--cal-from`, `--test-from`으로 바꾼다.

| 분할 | 기본 날짜 | 최소 경기 수 |
|---|---|---:|
| 학습 `fit` | 2026-08-01 전 | 30 |
| 보정 `calibration` | 2026-08-01 ~ 2026-08-26 | 20 |
| 시험 `test` | 2026-08-27부터 | 30 |

시험 경기의 초·말이 시작할 때마다 종료 시각을 예측해, 같은 표본에서 MAE(초)와 |오차| ≤ 300초 비율을 비교한다. 운영(`event_end.py`)과 같은 조건으로 계산한다.

- **경기 중에 받은 것이 확인된 투구만 평가한다.** `kbo_times.csv`에 시간대가 있는 `starts_at` 열이 있고, 투구가 `--observations`에 있으며 `received_at`이 실제 종료보다 늦지 않아야 한다. 나머지는 `samples_not_live`로만 센다. 평가할 표본이 없으면 승격할 수 없다.
- `시작 + 후보 분 > 투구 관측 시각`인 종료 후보만 쓴다. 남는 후보가 없으면 예측 실패(`failed`)다. 오차는 양쪽 모두 예측한 표본(`n`)으로 비교한다.
- 투구 속도는 그 투구를 받은 때까지 이미 받은 투구와 revision으로만 구한다. 늦게 온 투구나 정정은 그 전 시점의 평가에 쓰지 않는다.

| 묶음 | 내용 | 승격 판정 |
|---|---|---|
| `all` | 전체 | 쓴다 |
| `late` | 8회부터 | 쓴다 |
| `late_jamsil` | 잠실 8회부터 | 보고만 한다 |
| `timed` | 최근 투구 속도를 구할 수 있는 시점 | 후보에 속도 계수가 있으면 쓴다 |
| `unfiltered` | 필터 없이 계산한 모든 시험 표본 | 참고만 한다. 성능 근거가 아니다 |

아래 중 하나라도 해당하면 승격을 막는다. `promote`는 저장된 판정을 믿지 않고 다시 검사한다. 강제로 넘기는 옵션은 없다.

- 판정에 쓰는 묶음에서 MAE나 300초 적중률이 하나라도 나빠졌다 (`..._WORSE`)
- 기준보다 예측 실패가 많다 (`MORE_FAILURES`)
- 함께 예측한 표본이 없거나 30경기보다 적다 (`NO_COMMON_SAMPLES`, `TOO_FEW_GROUPS`)
- 음수 MAE, 0~1을 벗어난 적중률, 시험 분할보다 많은 `groups`처럼 있을 수 없는 값이나 빠진 항목이 있다 (`BAD_EVALUATION`)
- 어느 값도 1% 이상 좋아지지 않았다 (`NO_IMPROVEMENT`)
- 경기 수가 모자라거나 분할이 겹친다 (`TOO_FEW_...`, `SPLIT_OVERLAP`)
- 후보나 기준이 시험 기간을 이미 학습했다 (`..._SAW_TEST`)
- 비교한 뒤 승인된 버전이 바뀌었다 (`STALE_BASELINE`). `run`을 다시 한다
- 저장한 뒤 파일이나 평가가 바뀌었다 (`HASH_MISMATCH`)

최소 경기 수와 1%는 처음 정한 값이고 통계로 구한 값이 아니다. 같은 시험 경기로 여러 번 고르면 결과가 실제보다 좋아 보이므로, 새 경기가 쌓이면 `--test-from`을 뒤로 옮긴다.

## 시각이 있는 실측

투구 속도는 제공자가 실제로 기록한 투구 시각이 있어야 배울 수 있다. 시각은 두 곳에서 읽는다.

1. `p2026.csv.gz`의 `observed_at` 열 (시간대 필수)
2. `--observations`: 예측 관측 계약 v1의 `PITCH` JSONL. `--game-map`은 `event_session_id,game_id` 열이 있는 CSV이고 일대일이어야 한다

JSONL은 `kbo_times.csv`와 투구 파일에 이미 있는 경기에 **시각만 붙인다**. 새 경기는 두 파일에 먼저 넣는다. 투구 번호와 경기 상태 8개가 모두 같을 때만 붙이고, 수신 시각으로 대신 채우지 않는다. 버린 수는 이유별로 `observations`에 나온다. `state_mismatch`가 많으면 제공자가 볼카운트를 투구 전과 후 중 언제 기준으로 적는지 먼저 확인한다.

받은 때에 따라 쓰임이 다르다.

| 시각 | 학습의 투구 속도 | 시험 평가 |
|---|---|---|
| 경기 중에 받은 JSONL | 뒤 투구보다 늦게 받은 것만 뺀다 | 그때까지 받은 것만 쓴다 |
| 경기 뒤에 받은 JSONL, 투구 파일의 `observed_at` | 쓴다 | 쓰지 않는다. 그때 알았다는 근거가 없다 |

시험 자료가 모자라도 학습 방법은 바뀌지 않고 승격만 막힌다. 속도 계수를 배운 후보는 `timed`에서도 30경기 이상으로 통과해야 한다.

`coverage`는 분할별 투구 시각 보유율(`timed_rate`), 평가할 수 있는 경기 수(`games_live`), 속도를 구할 수 있는 경기 수(`games_with_pace`)다. `gaps`는 모자란 자료다. `blocks: true`이면 학습하지 않는다. `false`는 아래와 같다.

| `gaps` 항목 | 모자라면 |
|---|---|
| `test_games_received_in_game` | 학습은 하지만 승격할 수 없다 |
| `test_games_with_pitch_times` | 속도 계수가 있는 후보는 승격할 수 없다 |
| `fit_games_with_pitch_times` | 속도 계수를 배우지 않는다 |
| `calibration_innings_with_pitch_times` | 속도 계수가 빠지거나 일부 이닝에만 들어간다 |

## 저장

기본 위치는 `services/prediction/runs/training-cycle/`이고 커밋되지 않는다. 지우면 복귀할 수 없으므로 따로 보관한다. 다른 곳은 명령 앞에 `--registry PATH`로 정한다.

```text
event-end/
├─ active.json                      승인된 버전의 순서와 승격·복귀 이력
└─ versions/<파일 해시 12자>-<기록 해시 8자>/
   ├─ artifact.json                 event_pitch.json과 같은 형식
   └─ manifest.json                 파일 SHA-256, 입력·학습 코드의 SHA-256, 분할 경기, 비교, 보유율
```

모델 파일, 입력, 평가가 모두 같으면 같은 버전이다. 해시는 실수로 바뀐 파일을 찾는 용도이고, 서명이 아니다. 승격과 복귀를 동시에 실행하지 않는다.

### 실시간 예측과 잇기 (`end_model_version`)

경기 종료 모델에는 해시가 두 개 있다. 섞어 쓰지 않는다.

| 이름 | 무엇의 해시 | 쓰는 곳 |
|---|---|---|
| `sha256` | 파일 바이트 | 배포할 파일이 승격한 파일과 같은지 확인 |
| `end_model_version` | 읽은 계수 dict를 아래 식으로 적은 것 | 실시간 예측 `prediction_runs.events[].end_model_version`과 비교 |

```python
hashlib.sha256(json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
```

- `run`, `status`, `promote`, `rollback`의 출력에 나온다. 후보의 `manifest.json`에는 `record.notes.end_model_version`에 있다. 처음 등록한 운영 계수는 `status`의 `versions`에서 본다.
- 평가할 때는 `events[].end_model_version`과 같은 값을 가진 버전을 찾는다. `SCHEDULE`, `CONFIRMED`는 계수를 쓰지 않은 예측이라 잇지 않는다.
- 줄바꿈이나 키 순서만 다른 파일은 `sha256`이 달라도 `end_model_version`이 같다.

## 다른 모델

#564, #565의 학습도 같은 저장소와 기준을 쓸 수 있다. 각 학습기가 모델 파일과 평가 JSON을 만들고 아래처럼 등록한다. 그 뒤의 `status`, `promote`, `rollback`은 같다.

**운영 중인 파일이 없을 때.** `adopt`는 쓰지 않는다. 규칙 기준선과 비교한 평가로 바로 등록한다.

```bash
python ml/training_cycle.py register --model demand --artifact new.json --evaluation evaluation.json --input data.csv
python ml/training_cycle.py promote --model demand --version VERSION --reason "비교표 확인"
```

**운영 중인 파일이 있을 때.** `training_cycle.py`의 `DEPLOYED`에 `(파일 경로, 검사 함수)`를 더하고 `adopt`를 한 번 실행한 뒤 위와 같이 등록한다. 검사 함수는 쓸 수 없는 파일이면 `ValueError`를 낸다. 평가 없이 승인되는 것은 이 파일뿐이고 명령에서 다른 파일을 고를 수 없다.

```bash
python ml/training_cycle.py adopt --model demand --reason "지금 쓰는 모델"
```

`evaluation.json`의 예시다. `splits`를 실제 묶음 ID로 채운다. 학습 30개, 보정 20개, 시험 30개 이상이어야 한다.

```json
{
  "unit": "people",
  "baseline_sha256": null,
  "trained_through": {"candidate": "2026-08-26", "baseline": null},
  "test_from": "2026-08-27",
  "splits": {"fit": ["묶음 ID"], "calibration": ["..."], "test": ["..."]},
  "gate": ["all"],
  "slices": {"all": {
    "baseline": {"n": 100, "groups": 30, "mae": 12.0, "hit_rate": null, "failed": 0},
    "candidate": {"n": 100, "groups": 30, "mae": 10.0, "hit_rate": null, "failed": 0}
  }}
}
```

- `baseline_sha256`은 승인된 버전이 있으면 `status`에 나온 그 버전의 `sha256`이고, 없으면 `null`이다.
- `n`은 기준과 후보가 모두 예측한 표본 수, `groups`는 그 표본이 나온 시험 묶음 수(30 이상, 시험 분할 크기 이하), `failed`는 각자 예측하지 못한 표본 수다.
- `gate`에는 `all`이 꼭 있어야 한다. `hit_rate`를 쓰지 않는 모델은 양쪽 모두 `null`로 둔다.
- `trained_through.baseline`은 학습하지 않은 규칙 기준선일 때만 `null`이다.
- 등록하는 쪽이 계산한 평가를 그대로 받으므로 평가 코드는 따로 검토한다. `event-end`는 `run`으로만 등록한다.
