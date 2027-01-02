# 야구 관측 입력 (#570)

`services/prediction/baseball_feed.py`는 KBO 경기 점수와 실측 투구를 관측 계약 v1의 기록으로 바꾼다. 한 번 돌고 끝나므로 실시간은 밖에서 주기적으로 실행한다.

| 입력 | 만드는 기록 | 관측 시각 |
|---|---|---|
| API-SPORTS | `GAME_SCORE` (이닝 점수) | 항상 `null`. API가 주지 않는다 |
| 제공자의 실측 JSONL | `PITCH`, `END` | 제공자가 적은 값 그대로. 모르면 `null` |

점수로 투구나 투구 시각을 만들지 않는다. 경기 상태가 `FT`여도 끝난 시각은 모르므로 `END`를 만들지 않는다. D의 `latest()`는 관측 시각이 없는 기록을 빼므로 **API 점수는 예측에 쓰이지 않는다.**

## 실행

`services/`에서 실행한다. `live`와 `history`는 환경 변수 `API_SPORTS_KEY`가 필요하다.

```bash
# 1. 매핑을 만들 때 볼 경기 ID, 일정, 팀
python -m prediction.baseball_feed live --date 2025-05-10 --list-games

# 2. 점수 한 번. 날짜를 비우면 한국의 오늘
python -m prediction.baseball_feed live --games-map games.json
python -m prediction.baseball_feed live --game-id 101 --games-map games.json --store

# 3. 지난 기간. 한 시즌 안에서 어제까지
python -m prediction.baseball_feed history --from 2025-05-01 --to 2025-05-07 --games-map games.json --output scores.jsonl

# 4. 실측 투구와 종료
python -m prediction.baseball_feed pitches --input licensed.jsonl --games-map licensed-games.json --store
```

- 기본은 화면에 JSONL을 낸다. `--output`은 새 파일에만 쓰고, 이미 있는 파일은 덮어쓰지 않는다.
- `--store`를 붙일 때만 `prediction.observations.append`로 DB에 저장한다. 모두 저장하거나 모두 되돌린다. D가 없으면 API를 부르기 전에 멈춘다.
- 저장하기 전에 회차를 확인한다. `event_sessions`에 있고, `replay_id`가 비었고, `kind`가 `BASEBALL`이어야 한다. 하나라도 아니면 아무것도 저장하지 않는다.
- 여러 수집기가 함께 돌아도 서로 막지 않도록 `source`, `source_event_id`, `revision` 순서로 쓴다.
- `history`에는 `--store`가 없다. `live --store`도 시작한 지 36시간이 넘은 경기는 거절한다.
- 종료 코드: 0 성공, 1 오류, 2 명령을 잘못 씀, 3 요금제(`errors.plan`), 4 한도 초과.

## 경기 매핑

공급자의 경기 ID와 `event_session_id`를 사람이 직접 적는다. 날짜나 팀으로 짐작하지 않는다. 경기 ID는 공급자마다 다르므로 파일도 따로 둔다.

```json
{"101": "회차 ID"}
```

점수는 매핑에 없는 경기를 건너뛰고 수만 알린다. 실측 파일은 매핑에 없는 경기가 한 줄이라도 있으면 전체를 거절한다.

## 실측 JSONL

한 줄에 하나씩, 아래 칸을 모두 적는다. 다른 칸이 있으면 거절한다. 아래는 형식만 보여 주는 예시이므로 저장하지 않는다.

```json
{"source":"LICENSED","source_event_id":"p-250","game_id":"G1","kind":"PITCH","revision":0,"op":"UPSERT","observed_at":"2025-05-10T20:59:30+09:00","payload":{"inning":9,"bottom":1,"outs":2,"bases":0,"home":2,"away":3,"balls":1,"strikes":2,"pitch_no":250}}
{"source":"LICENSED","source_event_id":"end-G1","game_id":"G1","kind":"END","revision":0,"op":"UPSERT","observed_at":"2025-05-10T20:59:50+09:00","payload":{"confirmed_end_at":"2025-05-10T20:59:40+09:00"}}
```

- **ID**: 제공자의 `source_event_id`는 한 경기 안에서만 겹치지 않으면 된다. 기록에는 `PITCH`, `END`, 철회 모두 `경기 ID:제공 ID`로 남는다(위 예시는 `G1:p-250`). 경기 ID의 콜론 같은 기호는 `%3A`처럼 바뀐다.
- **범위**: `outs` 0~2, `balls` 0~3, `strikes` 0~2, `bases` 0~7. 3아웃, 4볼, 3스트라이크로 적힌 줄은 고치지 않고 거절한다.
- **정정**: 같은 `game_id`와 `source_event_id`에 더 큰 `revision`을 쓴다. `kind`는 바꿀 수 없다. 경기를 잘못 적었으면 그 경기에서 철회하고 맞는 경기에 새로 쓴다.
- **철회**: 철회할 관측과 같은 `game_id`와 `source_event_id`, 더 큰 `revision`에 `op`를 `CANCEL`로 쓴다. `payload`는 `{}`여도 된다. 경기 취소가 아니라 그 관측을 없던 것으로 한다는 뜻이다.
- **종료**: 실제로 끝난 시각을 아는 `END`만 받는다. 관측한 때나 받은 때보다 뒤인 종료 시각은 거절한다.
- `received_at`은 이 명령이 읽은 때로 채운다. 파일에 적을 수 없다.
- 한 줄이라도 틀리면 파일 전체를 거절하고 줄 번호만 알린다. 쓰는 중인 파일은 넣지 않는다.

## API-SPORTS

- `https://v1.baseball.api-sports.io/games`만 부르고 리다이렉트는 따라가지 않는다. 키, 주소, 오류 원문은 로그에 남기지 않는다.
- 환경 변수의 프록시와 인증서 설정은 쓰지 않는다(`trust_env=False`). 프록시를 거쳐야만 밖으로 나갈 수 있는 곳에서는 받지 못한다.
- 한 번 부를 때 연결, 응답 헤더, 본문을 모두 합쳐 30초(`TOTAL_SECONDS`)까지만 기다린다. 다시 부르면 30초를 새로 센다. 두 번 모두 느리면 사이의 2초를 더해 약 62초 뒤에 실패한다.
- 연결 오류, 시간 초과, 499, 5xx만 한 번 더 부른다. 요금제, 한도, 키 오류는 다시 부르지 않는다.
- `live`는 한 번에 1건(재시도하면 2건)을 쓴다. 1분마다 부르면 4시간에 240건이므로 요금제의 하루 한도를 먼저 확인한다. 남은 수는 실행할 때마다 나온다.
- `history`는 시즌 전체를 한 번에 받아 기간만 고른다. 2025년은 840건이 한 번에 왔다.
- 2026년은 `errors.plan`이 확인됐다. 지금 요금제로는 그 시즌의 실시간 점수를 받을 수 없다.
- 개정 번호가 없어 받은 때와 내용으로 `source_event_id`를 만든다. 점수가 그대로여도 부를 때마다 한 줄이 쌓인다.

## 시험

```bash
cd services && python -m pytest -q tests/test_baseball_feed.py
```

네트워크와 키를 쓰지 않는다. 회차 표를 확인하는 시험 하나만 Postgres와 Redis를 쓰고, 둘이 없으면 건너뛴다. D의 `append`는 흉내 낸 것이므로 실제 저장은 D를 합친 뒤 따로 확인한다.
