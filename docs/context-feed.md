# 지역 참고 자료 수집 (#572)

잠실의 날씨, 예보, 도로 속도, 지하철 도착, 인구를 받아 예측 관측 기록(계약 v1)으로 바꾼다. 코드는 `services/prediction/context_feed.py`이고 명령은 `services/`에서 실행한다.

지역 참고값이라 `event_session_id`는 항상 `null`이다. **예측 모델에는 넣지 않는다.**

## 실행

```bash
python -m prediction.context_feed                                   # 한 번 받아 JSONL로 출력. DB를 쓰지 않는다
python -m prediction.context_feed --source weather --source subway  # 고른 출처만
python -m prediction.context_feed --output prediction/runs/context.jsonl
python -m prediction.context_feed --store                           # 한 번 받아 DB에 저장
python -m prediction.context_feed --store --loop                    # 출처마다 제 주기로 계속
```

- `--store`는 `prediction.observations`와 그 표가 있어야 한다. 없으면 외부를 부르지 않고 이유를 적고 끝난다. 표만 없으면 받은 뒤 저장에서 실패한다.
- `city`는 DB를 읽으므로 `--store`이거나 `--source city`일 때만 받는다.
- 기록은 표준 출력, 진행과 실패 이유는 표준 오류로 나온다. 한 출처가 실패해도 나머지 출처는 그대로 내보낸다.
- **한 번 실행**(`--loop` 없음)의 종료 코드는 모두 성공하면 0, 한 출처라도 실패하면 1이다. 키가 없는 출처는 `건너뜀`으로 적고 실패로 세지 않는다.
- **`--loop`** 는 출처가 실패해도 끝나지 않고 다음 주기에 다시 받는다. 그래서 수집 실패는 종료 코드가 아니라 표준 오류의 `실패`로 확인한다. Ctrl+C(SIGINT)로 멈추면 앞선 실패와 상관없이 0이고, 받던 요청은 기다리지 않는다. SIGTERM은 따로 처리하지 않는다. `--store`인데 저장소 모듈이 없으면 반복을 시작하지 않고 1로 끝난다.
- `--output`은 파일 끝에 덧붙인다. 같은 관측을 다시 받으면 줄이 겹치므로 `source`와 `source_event_id`로 거른다.

## 출처

| `--source` | `kind` / `source` | 키 | `observed_at` | 참고 기간 | `--loop` 주기 |
|---|---|---|---|---|---|
| `weather` | `WEATHER` / `KMA` | `DATA_GO_API_KEY` | 초단기실황 발표 시각(정시) | 120분 | 10분 |
| `forecast` | `FORECAST` / `KMA` | `DATA_GO_API_KEY` | 단기예보 **발표** 시각 | 발표 후 6시간 | 30분 |
| `traffic` | `TRAFFIC` / `ITS` | `ITS_API_KEY` | ITS `createdDate` | 10분 | 5분 |
| `subway` | `SUBWAY` / `SEOUL_SUBWAY` | `SEOUL_SUBWAY_API_KEY` | 열차별 `recptnDt` | 10분 | 2분 |
| `city` | `CITY` / `SEOUL_CITYDATA` | 없음 (`city_snapshots`) | 인구 시각 `PPLTN_TIME` | 90분 | 5분 |

## 시각

| 칸 | 뜻 |
|---|---|
| `observed_at` | 제공자가 적은 관측 또는 발표 시각. 받은 시각으로 채우지 않는다 |
| `received_at` | 이 수집기가 받은 시각(UTC). `city`는 서울시에서 받은 때가 아니라 표에서 읽은 때다 |
| `payload.target_at` | 예보가 가리키는 시각. `FORECAST`와 `population_next`에만 있다 |
| `payload.valid_until` | 참고할 수 있는 끝. `observed_at` + 참고 기간 |

받을 때 이미 참고 기간이 지났거나 `observed_at`이 `received_at`보다 늦으면 버리고 수를 로그에 적는다. 모두 그런 값이면 그 출처는 실패다. 교통은 도로마다 가장 늦은 줄을 고르기 전에 미래 줄부터 빼고, 이 줄은 로그의 수에 들지 않는다.

원본에 개정 번호가 없어 `revision`은 항상 0이다. `source_event_id`는 종류, 관측 시각, 내용 해시로 만든다. 같은 내용을 다시 받으면 같은 ID이고, 내용이 바뀌면 다른 ID다. 그래서 같은 `target_at`의 예보가 발표마다 쌓인다. 읽는 쪽은 `observed_at`이 가장 늦은 것을 고른다.

## 값

단위는 `payload.units`에도 있다. 모르는 값은 0이 아니라 `null`이다.

- **날씨**: `temperature_c`(℃), `rain_mm`(앞 1시간 mm), `humidity_pct`, `wind_mps`. 격자는 62,126.
- **예보**: 앞으로 12시간, 한 시간에 한 기록. `1mm 미만`, `30.0~50.0mm`처럼 범위로 오면 `rain_mm`은 `null`이고 `rain_mm_min`, `rain_mm_max`만 채운다. 한쪽 경계가 결측 표시(900 이상)이거나 최소가 최대보다 크면 셋 다 `null`이다.
- **교통**: 제공 시각이 같은 도로끼리 한 기록. `links`는 도로별 km/h, `median_kmh`는 길이를 반영하지 않은 중앙값이다. 도로 수가 적은 기록도 있으니 `link_count`를 같이 본다.
- **지하철**: 종합운동장역에 오는 열차마다 한 기록. `arrival_seconds`(초)는 제공 시각 기준이다. 남은 시간을 모를 때도 원본이 0이라, 진입·도착일 때의 0만 0으로 적는다.
- **인구**: `population`(명). `잠실종합운동장`만 받는다. 환경 변수 `CITY_AREA`가 다른 곳이면 `city`는 DB를 읽지 않고 실패한다. 관측 시각이 미래인 줄은 빼고 마지막에 받은 줄을 쓴다. 비와 도로 속도가 `NaN`이면 `null`로 적는다. `population_next`의 음수(-999 등)도 `null`이고, 0명은 0으로 둔다. 비, 지하철 승차, 도로 속도는 `city_snapshots`에 제 시각이 없어 `unknown_time` 안에 따로 둔다.

## 통신

- 허용한 HTTPS 주소 세 곳만 부른다: `apis.data.go.kr`, `openapi.its.go.kr:9443`, `swopenapi.seoul.go.kr`. 다른 주소로 넘기는 응답(3xx)은 실패다.
- 연결·읽기는 한 번에 10초, DNS부터 본문 끝까지 모두 20초, 5MB까지. 연결 오류, 429, 5xx만 모두 3번까지 시도한다.
- 키, 주소, 응답 원문은 로그에 남기지 않는다. 실패는 상태 코드나 오류 종류만 적는다.
- 서울시 도시데이터는 https가 없어 여기서 부르지 않는다. `worker_predict.py`가 저장한 값을 읽기만 한다. 그 워커는 지금도 `SEOUL_API_KEY`를 평문으로 보낸다.
- 외부 응답을 모두 받은 뒤에 DB에 연결하고, 출처마다 한 트랜잭션으로 저장한다. 수집용 DB 계정을 따로 쓰려면 이 프로세스의 `DATABASE_URL`만 바꾼다.

## 시험

```bash
python -m pytest -q tests/test_context_feed.py
```

외부 응답은 지어낸 것이고 네트워크를 쓰지 않는다. `city_snapshots`를 읽는 시험 하나는 `DATABASE_URL`과 `REDIS_URL`이 없으면 건너뛴다.

## 확인하지 못한 것

- 진짜 키로 부른 적이 없다. 응답 모양은 공개 명세와 `navigation/traffic.py`를 따랐다.
- 지하철 API는 2027-01-02에 https로 연결되지 않았고 http로만 답했다(키 없이 확인). `subway`는 실패하고, http로 바꿔 부르지 않는다. 그래서 자동 수집에서도 뺐다.
- 기관별 하루 호출 한도. 주기를 줄이기 전에 확인한다. 실패하면 재시도도 한도에 든다.
- 자동 수집은 `k8s/context-feed.yaml`이 10분마다 한다. 설계는 [자동 수집](live-feeds.md)에 있다.
