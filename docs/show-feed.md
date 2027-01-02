# 공연 공지와 현장 실측 수집 (#571)

코드는 `services/prediction/show_feed.py`. 공지와 실측을 모아타 예측 관측 계약 v1의 기록으로 바꾼다.

| 명령 | 원본 | `source` | `kind` | 뜻 |
|---|---|---|---|---|
| `kopis` | KOPIS 공연 상세 | `KOPIS` | `SHOW_PLAN` | 공지한 공연기간, 공연 시간, 예정 소요시간 |
| `operator` | 현장 운영자가 적은 JSONL | `OPERATOR` | `SHOW`, `END` | 입장 누계, 지연, 앙코르, 취소, 실제 종료 |

공지는 계획일 뿐이다. 공지의 소요시간으로 종료 시각을 만들지 않고, `END`는 운영자 실측에서만 나온다. 행사 일정 원장(#549)을 채우거나 고치지 않는다.

## 실행

`services/`에서 실행한다. 한 번 돌고 끝나므로 cron 같은 것으로 되풀이한다.

```bash
# JSONL로 보기 (DB를 쓰지 않는다)
python -m prediction.show_feed kopis --mt20id PF000001 --event-session-id EXAMPLE-1
python -m prediction.show_feed operator --file operator.jsonl --event-session-id EXAMPLE-1

# DB에 저장
python -m prediction.show_feed kopis --mt20id <KOPIS 공연 ID> --event-session-id <회차 ID> --store
python -m prediction.show_feed operator --file <실측 파일> --event-session-id <회차 ID> --store
```

- 기록은 표준 출력, 안내와 오류는 표준 오류로 나간다.
- 끝난 코드: `0` 성공, `1` 실패, `2` 명령을 잘못 적음, `3` `KOPIS_API_KEY` 없음. 키는 `--store`여도 저장 모듈과 DB보다 먼저 확인하고, 없으면 KOPIS와 DB 어디에도 연결하지 않는다.
- KOPIS 공연 하나에 회차가 여럿이다. 어느 회차의 공지인지는 `--event-session-id`로 사람이 정한다.
- `--store`는 D의 `prediction.observations`와 `core.config.database_url()`을 쓴다. 모듈이 없으면 이유를 알리고 실패한다. 한 번의 실행은 한 트랜잭션이라 중간에 실패하면 모두 되돌린다.
- 같은 내용을 다시 저장하면 `이미 있음`으로 센다.
- 저장하기 전에 `event_sessions`에서 회차를 확인한다. 등록된 회차이고, 재생한 회차가 아니고(`replay_id`가 비어 있음), `kind`가 `CONCERT`나 `FAN_MEETING`이어야 한다. `OTHER`는 공연인지 알 수 없어 받지 않는다. `EXAMPLE-`로 시작하는 회차도 저장하지 않는다.
- `kopis --store`는 KOPIS를 부르기 전에 회차를 확인하고, 저장하는 트랜잭션에서 한 번 더 확인한다. 부르는 동안에는 DB에 연결하지 않는다.
- 수집용 DB 계정에는 `event_sessions` 읽기 권한도 필요하다.
- `source`, `source_event_id`, `revision` 순으로 저장한다. 수집기가 겹쳐 돌 때 서로 기다리다 멈추는 일을 줄인다.

## 실측 파일

한 파일에 한 회차, 한 줄에 기록 하나, UTF-8. 아래 일곱 항목을 모두 적고 다른 항목은 적지 않는다.

```jsonl
{"source_event_id":"gate-1900","event_session_id":"EXAMPLE-1","kind":"SHOW","revision":0,"op":"UPSERT","observed_at":"2027-01-01T19:00:00+09:00","payload":{"attendance":1200}}
{"source_event_id":"delay-1","event_session_id":"EXAMPLE-1","kind":"SHOW","revision":0,"op":"UPSERT","observed_at":"2027-01-01T19:05:00+09:00","payload":{"delay_min":10}}
{"source_event_id":"delay-1","event_session_id":"EXAMPLE-1","kind":"SHOW","revision":1,"op":"UPSERT","observed_at":"2027-01-01T19:05:00+09:00","payload":{"delay_min":15}}
{"source_event_id":"end-1","event_session_id":"EXAMPLE-1","kind":"END","revision":0,"op":"UPSERT","observed_at":"2027-01-01T21:12:00+09:00","payload":{"confirmed_end_at":"2027-01-01T21:10:00+09:00"}}
```

| 적을 것 | 방법 |
|---|---|
| 입장 누계 | `SHOW`의 `attendance`. 그때까지 들어온 사람 전체 |
| 지연, 앙코르 | `SHOW`의 `delay_min`, `encore_min`(0~600분) |
| 행사 취소 | `SHOW`의 `"status":"CANCELLED"`, `op`은 `UPSERT` |
| 실제 종료 | `END`의 `confirmed_end_at` |
| 새로 잰 값 | 새 `source_event_id`, `revision` 0 |
| 잘못 적은 값 고치기 | 같은 `source_event_id`, 더 큰 `revision` |
| 잘못 적은 기록 철회 | 같은 `source_event_id`와 `kind`, 더 큰 `revision`, `"op":"CANCEL"`, `"payload":{}` |

- `source_event_id`는 그 회차 안에서만 겹치지 않으면 된다. 영문, 숫자, `.`, `_`, `:`, `-`로 적는다(예: `gate:1900`). 내보낼 때 `회차 ID:source_event_id`로 바꾸므로 다른 공연과 섞이지 않는다. 회차 ID에 `:`이 있으면 그것만 `%3A`로 바꾼다. 정정과 철회에도 파일에는 처음 적은 짧은 ID를 그대로 적는다.
- `observed_at`은 운영자가 실제로 기록한 시각이고 시간대를 꼭 적는다. 모르면 `null`로 둔다. 이 기록은 남지만 실시간 예측에서는 빠진다.
- 받은 시각(`received_at`)은 수집기가 UTC로 적는다.
- 모르는 값은 0으로 적지 않고 항목을 뺀다. 0은 잰 결과가 0일 때만 쓴다.
- 지금보다 뒤의 시각, 기록한 시각보다 뒤의 종료는 받지 않는다. 기록하는 기기의 시계를 맞춰 둔다.
- 한 줄이라도 틀리면 파일 전체를 내보내지 않고 줄 번호와 이유만 알린다. 쓰는 중인 파일 대신 다 쓴 파일을 넘긴다.

## KOPIS

- `https://www.kopis.or.kr/openApi/restful/pblprfr/{mt20id}`만 부른다. 다른 주소로 넘기는 응답은 따라가지 않는다. 끊김, 시간 초과, 429, 5xx만 최대 3번 부른다. 한 번 부를 때마다 연결부터 헤더와 본문을 다 받을 때까지 15초를 넘기지 않는다.
- 키는 환경 변수 `KOPIS_API_KEY`. 키와 주소는 출력하지 않고, `httpx`가 남기는 KOPIS 주소 로그도 막는다.
- payload: `mt20id`, `period_from`, `period_to`, `schedule_text`(공지한 요일과 시간 그대로), `runtime_text`, `planned_runtime_min`. `1시간 30분`처럼 분명한 글만 분으로 바꾸고 나머지는 `null`로 둔다.
- `observed_at`은 KOPIS의 최종 수정 시각(`updatedate`, 한국 시각으로 읽음)이다. 항목이 없거나 비었으면 `null`이고 받은 시각으로 메우지 않는다. `2026-12-30 09:00:00`이나 뒤에 `.0` 같은 초 아래 숫자가 붙은 모양만 읽고, 다른 값이 적혀 있거나, 안에 다른 요소가 있거나, 항목이 두 번 나오면 오류(`1`)로 끝난다.
- 개정번호가 없어 회차·수정 시각·내용으로 `source_event_id`를 만든다. 내용이 바뀌면 새 기록이 된다.

## 확인하지 못한 것

- 키가 없어 실제 KOPIS 응답을 받아 보지 못했다. XML 항목 이름, 특히 `updatedate`의 유무와 모양, 오류 응답의 `returncode`는 첫 실제 호출에서 확인한다.
- D의 `prediction.observations`가 이 브랜치에 없어 실제 저장은 D를 합친 뒤 확인한다.

## 시험

위의 실행 명령과 같이 `services/`에서 실행한다.

```bash
pytest -q tests/test_show_feed.py
```

외부로 나가지 않는다. 느린 헤더 시험만 이 컴퓨터 안(`127.0.0.1`)에 잠깐 서버를 띄운다. `DATABASE_URL`이 없으면 실제 표로 회차를 가리고 되돌리는 시험 하나는 건너뛴다.
