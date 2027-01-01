# 예측 관측과 실행 이력 (prediction_observations, prediction_runs)

예측에 쓰는 실제 관측을 수정 이력째 쌓고, 예측마다 무엇을 썼는지 남긴다. 수집기(A, B, C)가 쓰고 수요 예측 워커(F)와 평가(G)가 읽는다. 행사 일정 원장(#549)을 대신하지 않으며, 예측 결과의 규격은 [demand-forecast.md](demand-forecast.md) 그대로다.

## 규칙

- 실제로 관측한 자료만 운영 DB에 넣는다. 예시와 재생 자료는 시험 DB에만 넣는다. 저장 함수는 둘을 가리지 못한다.
- 관측은 고치거나 지우지 않는다. 정정과 철회는 새 `revision`으로 넣는다. DB가 `update`와 `delete`를 거부한다.
- 모르는 관측 시각은 null로 둔다. 수집 시각을 투구나 종료 시각으로 옮겨 적지 않는다.
- 키, 요청 주소, 개인 호출 원문은 넣지 않는다.

## 함수

`services/`에서 `from prediction import observations`로 부른다. 잘못된 입력과 충돌은 `ValueError(사유)`, DB 오류는 psycopg 예외 그대로다.

| 함수 | 결과 |
|---|---|
| `append(conn, record) -> bool` | 새로 저장하면 `True`, 이미 있는 내용이면 `False` |
| `latest(conn, event_session_id, as_of) -> list[record]` | `as_of`에 알 수 있던 관측. `None`은 잠실 지역 관측 |
| `save_run(conn, forecast_id, as_of, model_version, events, inputs, elapsed_ms) -> bool` | 새로 저장하면 `True`, 같은 내용의 재시도면 `False` |

| 사유 | 뜻 |
|---|---|
| `INVALID_OBSERVATION`, `INVALID_RUN`, `AS_OF_INVALID` | 규격에 맞지 않음. DB를 부르기 전에 거부한다 |
| `OBSERVATION_CONFLICT` | 같은 `revision`인데 내용이 다름 |
| `OBSERVATION_TARGET_CHANGED` | 같은 관측의 회차나 `kind`를 바꾸려 함 |
| `RUN_CONFLICT` | 같은 `forecast_id`인데 내용이 다름 |

### 트랜잭션

- 어느 함수도 부르는 쪽의 트랜잭션을 commit하지 않는다. autocommit이 아닌 연결은 부르는 쪽이 `commit()`해야 남는다. autocommit 연결을 트랜잭션 밖에서 쓰면 한 건씩 바로 저장된다.
- 충돌(`ValueError`)이 나도 앞서 저장한 건은 그대로이고 트랜잭션을 이어 쓸 수 있다.
- 같은 관측을 동시에 저장하면 앞 트랜잭션이 끝날 때까지 기다린다. 외부 요청은 트랜잭션 밖에서 마친다. 여러 건을 묶을 때는 `(source, source_event_id)` 순으로 넣어야 서로 기다리는 교착을 피한다.
- 격리 수준은 기본값(`READ COMMITTED`)을 쓴다.
- 수집기는 별도 DB 계정을 권한다. 예측 워커는 같은 계정의 트랜잭션이 끝나기를 기다리므로, 계정을 같이 쓰면 오래 걸리는 수집이 `CALL_WRITES_PENDING`을 만든다. 필요한 권한은 `prediction_observations`의 `select`, `insert`뿐이다.

## 관측 record

아래 10개 키가 모두 있어야 하고 다른 키는 거부한다.

| 키 | 값 |
|---|---|
| `schema_version` | `1` |
| `source` | 공급자. 현장 입력은 `OPERATOR`, 계약 자료는 `LICENSED` |
| `source_event_id` | 공급자 안에서 유일한 관측 식별자. 원본에 개정 번호가 없는 스냅샷은 관측 시각과 내용으로 만든 별도 ID를 쓴다 |
| `event_session_id` | 행사 관측은 회차 ID, 지역 관측은 null. 회차가 실제로 있는지는 확인하지 않는다 |
| `kind` | 아래 표 |
| `revision` | 0 이상의 정수(64비트) |
| `op` | `UPSERT` 또는 `CANCEL`(원관측 철회) |
| `observed_at` | 시간대가 있는 ISO 8601 또는 null |
| `received_at` | 수집기가 받은 시각. 시간대가 있는 ISO 8601 |
| `payload` | JSON 객체 |

내용이 같은지는 `received_at`을 빼고 견준다. 시각은 UTC 순간으로, `payload`는 `jsonb`로 견주므로 키 순서는 상관없고 `1`과 `true`는 다르다. 재수신하면 처음 받은 시각을 남긴다.

| `kind` | 회차 | `UPSERT`의 `payload` |
|---|---|---|
| `PITCH` | 필수 | 정수 `inning`, `bottom`, `outs`, `bases`, `home`, `away`, `balls`, `strikes`, `pitch_no` 모두 필수 |
| `GAME_SCORE` | 필수 | 이닝 점수. 투구가 아니다 |
| `END` | 필수 | `confirmed_end_at` 필수. 실제 종료 시각이며 `received_at`보다 늦으면 거부한다 |
| `SHOW` | 필수 | 선택 `delay_min`, `encore_min`, `attendance`, `status`. `status=CANCELLED`는 행사 취소이고 `op=CANCEL`과 다르다 |
| `SHOW_PLAN` | 필수 | 공지 정보. 실제 종료가 아니다 |
| `CITY` | null | 인구(명) |
| `WEATHER` | null | 기온(℃), 강수(mm) |
| `FORECAST` | null | 기온(℃), 강수(mm). `target_at` 필수. 발행 시각은 `observed_at`에 적는다 |
| `TRAFFIC` | null | 속도(km/h) |
| `SUBWAY` | null | 도착까지(초) |

필수라고 적지 않은 `payload`의 내용은 저장할 때 확인하지 않는다. `CANCEL`의 `payload`는 `{}`여도 된다.

## 기준 시각 조회

`latest`는 한 문장으로 읽으며 다음 순서로 고른다.

1. `received_at`과 `ingested_at`이 모두 `as_of` 이전인 것만 본다. `ingested_at`은 DB가 적는 저장 시각이라, 사후에 들여온 자료가 과거 예측에 섞이지 않는다.
2. 관측(`source`, `source_event_id`)마다 가장 높은 `revision`을 고른다.
3. 고른 것이 철회이거나, 관측 시각이 없거나, `as_of`나 `received_at`보다 늦으면 뺀다. 이때 옛 `revision`으로 돌아가지 않는다.
4. 지역 관측은 `observed_at`이 오래된 것을 뺀다. `CITY` 90분, `WEATHER` 120분, `FORECAST` 6시간, `TRAFFIC`과 `SUBWAY` 10분까지 쓴다.
5. `OPERATOR`, `LICENSED`, 기타 순으로, 같은 순위는 `observed_at`, `received_at`, `source_event_id`의 역순으로 준다. 같은 사실이 여럿이면 앞의 것을 쓴다.

돌려주는 record는 위 10개 키이고 시각은 UTC 문자열(`+00:00`)이다.

부르는 쪽이 할 일:

- 투구 번호의 중복 제거, 최근 20개, 5분 유효는 여기서 거르지 않는다. 회차의 투구를 모두 준다.
- 저장이 `as_of` 전에 시작됐어도 commit이 조회보다 늦으면 그 조회에는 없고 나중 조회에는 있다. 무엇을 썼는지는 다시 조회하지 말고 `prediction_runs.inputs`로 확인한다.
- 과거 학습 자료는 이 함수로 만들지 않는다.

## 실행 이력

`prediction_runs`는 `demand_forecasts`와 `forecast_id`로 잇는다. 외래 키는 없다. `UNKNOWN` 예측도 남긴다.

| 열 | 값 |
|---|---|
| `forecast_id` | 예측 ID (기본키) |
| `as_of`, `model_version` | 예측 헤더와 같은 값 |
| `events` | `[{"event_id", "predicted_end_at", "method", "status", "end_model_version"}]`. 다섯 키 필수, `predicted_end_at`은 ISO 8601 또는 null |
| `inputs` | 쓴 관측의 `[{"source", "source_event_id", "revision"}]`. 다른 키는 거부한다 |
| `elapsed_ms` | 걸린 시간(정수 ms). 재시도를 견줄 때 빼고, 처음 값을 남긴다 |

예측과 같은 트랜잭션에서, 새로 발행했을 때만 저장한다. 호출 조회를 마친 뒤에 연다.

```python
with conn.transaction():
    is_new = demand_store.publish(conn, header, rows)
    if is_new:
        observations.save_run(conn, header["forecast_id"], header["as_of"], header["model_version"], events, inputs, elapsed_ms)
```

실측 정답과 개인 호출 원문은 넣지 않는다. 평가는 `END` 관측과 별도 실측 자료를 쓴다.

## 마이그레이션

`0023`의 부모는 항상 `0022`다. 지금 브랜치는 `0020 → 0022 → 0023`이다. #569의 `0021`을 합치는 방법은 `0022`나 `0023`을 이미 적용한 DB가 있는지에 따라 다르다. 개발, 시연, 운영 DB마다 `alembic current`로 확인한다.

| 적용 여부 | 방법 | 순서 |
|---|---|---|
| 어느 DB에도 적용하지 않음 | #569를 먼저 반영하고, `0022`를 처음 적용하기 전에 그 부모를 `0021`로 정한다 | `0020 → 0021 → 0022 → 0023` |
| 한 곳이라도 적용함 | `0021`, `0022`, `0023`의 부모를 그대로 두고 병합 revision을 더한다 | `0020 → 0021`과 `0020 → 0022 → 0023`이 병합 revision에서 만난다 |

**이미 적용한 revision의 부모는 바꾸지 않는다.** DB의 `alembic_version`에는 마지막 번호만 남는다. `0023`인 DB에서 `0022`의 부모를 `0021`로 바꾸면 Alembic은 `0021`도 적용된 것으로 보고 오류 없이 건너뛴다. head가 하나로 보여도 `0021`의 표는 없다.

병합 revision은 `0021`의 부모가 `0020`인 상태에서 만든다. 번호는 그때 비어 있는 다음 번호를 쓴다. 아래는 `0024`가 비어 있을 때다.

```bash
cd services
alembic heads                 # 0021과 0023, 둘이어야 한다
alembic merge -m "merge 0021 and 0023" --rev-id 0024 0021 0023
alembic heads                 # 0024 하나
alembic upgrade head          # 0023인 DB에는 0021과 0024만 적용된다
```

병합 revision의 `down_revision`은 `("0021", "0023")`이고 `upgrade`와 `downgrade`는 비워 둔다. 새로 설치하는 DB도 같은 파일로 모두 적용된다. 어느 방법이든 배포 전에 `alembic heads`가 하나인지 보고, 적용한 뒤에 `0021`의 표가 실제로 있는지 확인한다.

되돌리면(`alembic downgrade 0022`) 두 표와 쌓인 이력이 모두 지워진다.

### 시험

`services/tests/test_observations.py`가 임시 DB와 임시 revision 폴더에서 확인한다. `0021`은 표 하나를 만드는 시험용 대역이며 #569의 실제 파일이 아니다.

| 시험 | 확인하는 것 |
|---|---|
| `test_migration_follows_0022_with_a_single_head` | 저장소의 `0023` 부모가 `0022`이고 head가 하나 |
| `test_migration_goes_down_and_up_alone` | `0023`만 내렸다 다시 올림 |
| `test_0021_before_the_first_install_makes_one_line` | 적용 전이면 `0021 → 0022 → 0023` 한 줄로 설치 |
| `test_0021_after_install_needs_a_merge_revision` | `0022`나 `0023`을 적용한 DB는 병합 전에 head가 둘이라 거부되고, 병합하면 `0021`이 적용되며 쌓인 관측이 남음 |
| `test_changing_the_parent_after_install_skips_0021` | 적용한 뒤 부모를 바꾸면 `0021`이 빠짐 (금지하는 이유) |

#569를 실제로 합친 뒤에는 그 파일로 위 명령을 다시 확인한다.
