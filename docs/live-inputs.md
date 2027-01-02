# 실시간 관측을 새 호출 예상에 반영하기

매분 도는 [새 호출 예상](contracts/demand-forecast.md)에 투구, 종료, 지연, 관객 수, 취소를 반영한다. 코드는 `services/prediction/live_inputs.py`이고 `demand_worker.run_once`가 부른다. `demand_forecasts`와 행의 규격은 바뀌지 않는다.

## 켜기

`worker-predict`의 환경 변수에 `DEMAND_OBSERVATIONS=1`을 넣고 워커를 다시 켠다. 새 호출 예상의 설정(`DEMAND_EVENT_VENUE_ID`, `DEMAND_PROFILES`)도 있어야 한다. 그 밖의 값이나 미설정이면 꺼진 것이고, 관측 저장소 없이 지금처럼 동작한다.

켜기 전에 관측 저장소(`prediction/observations.py`)와 마이그레이션 `0023`이 있어야 한다. 없으면 그 분은 발행하지 않고 로그에 오류 종류와 난 곳만 남는다. 모듈이 없으면 `RuntimeError (… > live_inputs.py:줄)`, 표가 없으면 `UndefinedTable (…)`이다. 되돌릴 때는 설정을 지우고 워커를 다시 켠다.

## 반영 순서

1. 실제 회차를 읽고 `as_of`를 정한다.
2. 회차마다 `observations.latest(conn, 회차, as_of)`를 부른다.
3. 취소된 회차를 뺀다.
4. 남은 회차는 확정 종료 → 최근 투구 → 예정 순으로 하나를 고른다.
5. 호출을 읽고 `build_rows`로 계산한다. 회차가 모두 취소됐으면 호출만 읽고 계산하지 않는다.
6. 예측과 실행 이력을 한 트랜잭션에 저장한다.

모두 취소된 분에도 호출 조회가 사유를 내면 그 사유를 적는다. `CALL_REBOOKED_AFTER_AS_OF`와 `CALL_CHANGED_AFTER_AS_OF`는 [앞의 `OK`를 만료](contracts/demand-forecast.md#앞-ok의-조기만료)시켜야 해서 취소가 가리면 안 된다. `ALL_SESSIONS_CANCELLED`는 워커만 붙인다. 모델이 같은 코드를 내면 `INVALID_INPUT`이다.

| 관측 | 회차에 하는 일 |
|---|---|
| `SHOW` `status=CANCELLED` | 회차를 뺀다. 모두 취소면 문서가 `UNKNOWN`(`ALL_SESSIONS_CANCELLED`)이다. 평소 수요를 몰라 0명으로 적지 않는다 |
| `SHOW` `attendance` | `attendance`를 바꾼다 |
| `END` `confirmed_end_at` | `confirmed_end_at`(datetime)을 넣는다. 지연과 투구는 쓰지 않는다 |
| `PITCH` | `pitch`에 현재 투구를, 그 안의 `recent`에 앞선 투구를 번호순으로 넣는다. 합쳐서 최대 20개다 |
| `SHOW` `delay_min`, `encore_min` | `expected_end_at`에 더한다. 예정 종료가 비었으면 [어림한 종료](contracts/demand-forecast.md#빈-종료와-관객-수의-어림)에 더한다. 어림도 없으면 더하지 않고, 투구도 없으면 그 회차의 종료는 미상이다 |

`GAME_SCORE`, `SHOW_PLAN`과 지역 자료(`CITY`, `WEATHER`, `FORECAST`, `TRAFFIC`, `SUBWAY`)는 모델에 넣지 않는다.

`SHOW`의 항목은 따로 고른다. 지연과 관객 수를 다른 관측이 알려도 둘 다 쓴다. 같은 항목이나 같은 투구 번호가 여럿이면 `OPERATOR` > `LICENSED` > 기타, 그다음 `observed_at`, `received_at`, `source_event_id`가 큰 것을 쓴다.

## 쓰지 않는 관측

- 원천, 관측 ID, 종류가 비었거나 시각에 시간대가 없음
- `observed_at ≤ received_at ≤ as_of`가 아님
- 회차의 `starts_at` 전에 관측한 투구. 이런 투구뿐이면 예정을 쓴다
- 현재 투구를 관측한 지 5분이 넘음 (투구 전체를 쓰지 않는다)
- 투구 값이 정수가 아니거나 범위 밖. `outs` 0~2, `balls` 0~3, `strikes` 0~2
- 종료가 회차 시작 전이거나 관측 시각보다 늦음
- 지연과 앙코르가 0~600분 밖, 관객 수가 0 이상의 정수가 아님

틀린 관측은 건너뛰고 다음 순위를 쓴다. 로그에는 남기지 않으므로 자료가 끊긴 것은 `prediction_runs.events`의 `method`가 `SCHEDULE`로 바뀐 것으로 안다.

## 실행 이력 (prediction_runs)

새로 발행할 때만, 예측과 같은 트랜잭션에 저장한다. 한쪽이 실패하면 둘 다 남지 않는다. 같은 예측을 다시 저장하면 최초 이력을 둔다. `UNKNOWN` 문서에도 남긴다.

`events`는 회차마다 한 줄이다.

| 키 | 값 |
|---|---|
| `event_id` | 회차 ID |
| `method` | `CONFIRMED`, `PITCH_RIDGE`, `PITCH_PACE`, `SCHEDULE`. 취소는 `CANCELLED`, 종료 모델이 답하지 못하면 null |
| `predicted_end_at` | `end_samples`의 중앙값(UTC). 모르거나 취소면 null |
| `status` | `OK`, `UNKNOWN`, `CANCELLED` |
| `end_model_version` | `PITCH_*`는 쓰고 있는 계수(`event_end.model()`)의 SHA-256, 그 밖은 `SCHEDULE`이나 `CONFIRMED`. 모르거나 취소면 null |

`inputs`는 쓴 관측의 `source`, `source_event_id`, `revision`이다. 본문은 옮기지 않는다. 투구는 `PITCH_RIDGE`면 현재 투구 하나, `PITCH_PACE`면 모델에 넘긴 투구 중 번호가 `현재 pitch_no - 20`보다 큰 것을 적고, 그 밖에는 적지 않는다.

계수의 해시는 키를 정렬하고 공백을 뺀 UTF-8 JSON으로 구한다(`json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)`). 모델은 계수를 한 번만 읽어 두므로 파일을 바꿔도 워커를 다시 켜기 전에는 해시가 그대로다. 파일 자체의 해시와는 다르다.

`CONFIRMED`는 실제 종료를 그대로 옮긴 값이다. 종료 예측의 정확도를 잴 때는 뺀다.

`elapsed_ms`는 회차를 읽기 시작해 저장하기 직전까지다. 기준 시각과 늦은 호출을 기다린 시간도 들어 있고 저장 시간은 빠진다.

## 한계

- 관측은 `as_of` 직후 한 번 읽는다. 그때 아직 커밋되지 않은 관측은 다음 분에 쓴다.
- 지연은 회차의 `expected_end_at`에 더한다. 회차 수집(#549)이 이미 지연을 반영한 값을 넣으면 두 번 더해진다. 둘 중 한 곳에서만 반영한다.
- `ALL_SESSIONS_CANCELLED`는 앞의 `OK`를 만료시키지 않는다. 취소 전에 낸 예측이 최대 120초 남는다.
- 이력 저장이 실패하면 앞 `OK`의 조기만료도 함께 취소된다. 앞 `OK`는 원래 만료까지 남는다.
- 경기 도중 취소돼 관객이 나오는 경우도 회차를 뺀다. 이때는 `CANCELLED` 대신 `END`로 적어야 나오는 사람을 센다.
- `build_rows`가 종료 추정을 돌려주지 않아 이력을 적을 때 종료 모델을 한 번 더 부른다.

## 시험

`services/`에서 실행한다. `DATABASE_URL`이 없으면 저장 시험을, `event_end.py`가 없으면 진짜 모델과 맞추는 시험을 건너뛴다.

```bash
pytest -q tests/test_live_inputs.py tests/test_demand_publisher.py
```
