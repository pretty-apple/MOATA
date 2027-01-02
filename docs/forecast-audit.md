# 운영 예측 감사 (#576)

`ml/forecast_audit.py`는 저장된 예측을 실제 종료, 격자 실측과 이어 모델별 정확도와 발행 상태를 JSON으로 낸다. 정확도는 #567의 `ml/forecast_evaluation.py`가 계산한다. DB에는 아무것도 쓰지 않는다.

## 실행

저장소 루트에서 실행한다. `--db`에는 `services/requirements.txt`의 라이브러리와 `0023` 마이그레이션, `prediction/observations.py`가 필요하다. 주소는 `DATABASE_URL`(또는 `DB_HOST` 등)에서 읽고, 없으면 로컬 DB를 쓴다. 나머지는 표준 라이브러리만 쓴다.

```bash
python ml/forecast_audit.py 평가정보.json --db       # 운영 DB
python ml/forecast_audit.py 입력.json                # DB 없이, 뽑아 둔 실제 자료
python ml/forecast_audit.py 입력.json --example      # 예제 자료
python -m unittest discover -s ml -p test_forecast_audit.py
```

| 옵션 | 뜻 |
|---|---|
| `--late-seconds 120` | 기준 시각부터 발행까지 이보다 오래 걸리면 지연. 아직 이만큼 지나지 않은 분은 누락이 아니라 `not_due`로 센다 |
| `--full` | 평가기의 전체 결과(구간별, 격자별)도 `report`에 넣는다 |

종료 코드는 `0` 정상, `1` 평가하지 못한 모델이 있음, `2` 중단이다. 정확도가 낮거나 누락이 많아도 `0`이므로, 알림은 결과의 숫자로 건다.

## 평가 정보

DB에 없어서 사람이 적는 값이다. 모든 시각에 시간대가 있어야 한다.

```json
{
  "dataset": "REAL",
  "models": {"모델 버전": {"game_ids": ["학습에 쓴 경기"], "data_until": "2026-11-01T00:00:00Z"}},
  "origins": {"event_venue_id": ["격자 8칸"]},
  "events": [{"source": "REAL", "event_id": "회차 ID", "game_id": "경기 ID", "event_venue_id": "..."}],
  "expected_runs": [{"event_id": "회차 ID", "from": "2026-12-01T11:00:00Z", "until": "2026-12-01T12:30:00Z"}],
  "actuals": [{
    "source": "REAL", "game_id": "경기 ID", "event_venue_id": "...", "start_at": "2026-12-01T12:00:00Z", "origin": "격자",
    "exits": 10, "taxi_people": null, "parties": null,
    "basis": {"exits": "MEASURED", "taxi_people": null, "parties": null}
  }]
}
```

- `models`에는 수요 모델(`demand_forecasts.model_version`)과 종료 모델(`prediction_runs.events[].end_model_version`)을 모두 적는다. 둘은 다른 버전이고 따로 평가한다. 빠진 모델은 `MODEL_META_MISSING`이다. 학습하지 않는 `SCHEDULE`, `CONFIRMED`는 적지 않아도 된다.
- `expected_runs`는 1분마다 예측이 나왔어야 할 기간이다. `until`은 들어가지 않는다.
- `actuals`는 평가기의 형식 그대로다. **모르는 값은 `null`로 둔다.** 0은 실제로 0명을 센 경우에만 쓴다. 평가 시각까지 끝나지 않은 5분 구간이나 평가 시각 뒤에 호출한 팀이 있으면 `ACTUAL_FROM_FUTURE`로 중단한다.
- 실제 종료는 적지 않는다. END 관측에서만 읽는다.

DB 없이 실행할 때는 아래 칸도 넣는다. 형식의 예는 `ml/test_forecast_audit.py`의 `data()`다.

| 칸 | 내용 |
|---|---|
| `evaluated_at` | 평가 시각 |
| `demand_forecasts` | `demand_forecasts`의 줄 + `source` + `rows`(`demand_forecast_rows`의 줄) |
| `runs` | `prediction_runs`의 줄 |
| `outcomes` | `observations.latest()`가 준 END, SHOW 기록 |
| `input_times` | 예측에 쓴 관측의 `source, source_event_id, revision, observed_at, received_at, ingested_at`. 앞의 세 값이 같은 줄이 둘이면 `INPUT_TIME_DUPLICATE`로 중단한다 |

## 잇는 방법

| 무엇 | 방법 |
|---|---|
| 예측과 실행 이력 | `forecast_id`. 기준 시각이나 모델 버전이 다르면 중단한다 |
| 종료 예측과 실제 종료 | `event_id` = 관측의 `event_session_id` |
| 수요 예측과 실측 | 행사장 + 격자 + `start_at` |
| 실제 종료가 여럿일 때 | `OPERATOR` > `LICENSED` > 기타. 같으면 가장 늦게 관측한 것 |
| 실제 종료로 쓰지 않는 것 | 공지(`SHOW_PLAN`), 철회, 관측 시각보다 뒤의 종료, 취소된 행사 |
| 행사 취소 | `status`가 있는 SHOW 중 위 순서로 고른 것이 `CANCELLED`일 때. 관객수만 담은 SHOW는 보지 않는다 |
| 모델의 평가 대상 | 그 모델이 예측한 행사와 5분 구간만. 자기가 학습한 경기를 예측했으면 `REJECTED` |
| 미래 정보 검사 | 실행 이력의 `inputs`로 관측, 수신, 저장 시각을 찾는다. 기준 시각보다 늦은 것이 하나라도 있으면 그 예측의 종료 모델과 수요 모델이 모두 `REJECTED` |
| 평가 시각 뒤에 발행된 예측 | 정확도와 발행 상태에서 모두 뺀다(`issued_after_evaluation`) |

같은 모델이 같은 행사와 시각을 두 번 예측했으면 먼저 발행한 것만 쓴다(`duplicates_skipped`).

## 결과 읽기

- `end_models.<버전>.MEASURED`: `within_5min_rate`(300초까지 적중), `mae_seconds`, `bias_seconds`(음수면 이르게 예측). `LEAD_10_20`은 실제 종료 10~20분 전의 예측, `ALL`은 종료 전 전체다.
- `demand_models.<버전>.MEASURED`: 나온 사람, 택시 탈 사람, 팀 수, 팀 인원의 `mae`와 `bias`. `by_origin`은 격자별이다.
- `MEASURED`(실측)와 `ESTIMATED`(추정)는 합치지 않는다. 표본이 없으면 `NOT_EVALUATED`와 `null`이다.
- `monitoring.runs`: `unissued`(미발행), `unknown`(전체 미상), `partly_unknown`(일부 격자 미상), `gaps`(이어진 미발행).
- `monitoring.end_by_event`: 위에 더해 `not_recorded`(예측은 나왔지만 이 행사의 종료 예측 기록이 없음)와 `cancelled`(행사 취소로 종료 시각을 내지 않음). 취소는 누락이 아니므로 `missing_rate`의 분모에서 빼고 채점하지도 않는다(`links.cancelled_forecasts`).
- `monitoring.issue_delay_seconds`, `elapsed_ms`: 발행 지연과 계산 시간.
- `monitoring.collection_delay_seconds`: 관측에서 수신까지(`observed_to_received`), 수신에서 저장까지(`received_to_stored`) 걸린 시간. 예측에 쓴 관측만 세고, 평가 시각 뒤에 수신하거나 저장한 것은 뺀다. 너무 늦어 쓰지 못했거나 아예 오지 않은 관측은 여기에 나오지 않는다.
- `links`: 이력이 없는 예측, 찾지 못한 입력, 적지 않은 행사, 재생 중이라 뺀 예측 등의 수.

조심할 점:

- 누락률은 `monitoring`에서 본다. `--full`의 `report`에 있는 누락률은 같은 행사나 구간을 다른 모델이 예측한 분까지 그 모델의 미발행으로 센다.
- 수요 모델의 `input_time_unverified`는 항상 전체 수다. 수요 예측에 쓴 호출의 시각은 실행 이력에 없어 확인할 수 없다.
- `performance_evidence`가 `false`면 성능 근거로 쓰지 않는다. 실제 자료이고, 경고가 없고, 실측(`MEASURED`)으로 채점한 표본(`measured_samples`)이 있을 때만 `true`다.
- 로컬 DB에는 지어낸 호출이 있을 수 있어 `LOCAL_DATABASE` 경고와 함께 `false`가 된다. 터널로 운영 DB에 `localhost`로 붙어도 마찬가지다. 로컬 DB에서 뽑은 자료를 파일로 평가할 때는 입력에 `"warnings": ["LOCAL_DATABASE"]`를 넣는다.
- 행사장에서 시연 재생이 켜져 있던 동안의 예측은 정확도에서 뺀다. 발행 상태에는 센다.
