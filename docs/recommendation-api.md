# 승차 지점 추천 API

> **초안이며 일부가 지금 코드와 다르다.** 시연 모드(`SIM_ONLY`, `REPLAY`, `SHADOW`)는 없앴고, 표 `planning_sites`는 `planning_places`로 바뀌었다. 다르면 [pickup-planning.md](pickup-planning.md)와 마이그레이션 0021을 따른다.

> **초안.** `GET /api/v1/admin/planning/status`만 서버에 있고 나머지 새 API는 없다. 팀 합의 전에는 주소와 이름이 바뀔 수 있다.

기사 추천은 이슈 #500의 연동안과 PR #520의 기사 앱이 이미 정한 모양을 따른다. 승객과 운영자 API의 주소와 이름은 이 문서에서 처음 제안한다.

## 한눈에 보기

| 대상 | 방법과 주소 | 상태 |
|---|---|---|
| 기사 | `GET /api/v1/driver/zone-recommendations/current` | 새로 만듦. 앱이 호출할 준비를 마침 |
| 기사 | `POST /api/v1/driver/zone-recommendations/{recommendation_id}/responses` | 새로 만듦. 앱이 호출할 준비를 마침 |
| 승객 | `GET /api/v1/customer/calls/{call_id}/pickup-hold` | 새로 만듦. 제안 |
| 승객 | `POST /api/v1/customer/calls/{call_id}/pickup-hold/responses` | 새로 만듦. 제안 |
| 운영자 | `GET /api/v1/admin/planning/places` | 새로 만듦. 제안 |
| 운영자 | `POST /api/v1/admin/planning/sites` | 새로 만듦. 제안 |
| 운영자 | `PUT /api/v1/admin/planning/places/{place_id}/permission` | 새로 만듦. 제안 |
| 운영자 | `GET /api/v1/admin/planning/status` | **구현함** |
| 운영자 | `GET /api/v1/admin/pickup-zones` | **이미 있음.** 대기 인원과 빈 칸을 준다. 추천 계획은 들어 있지 않다 |

**추천은 배차가 아니다.** 수락해도 운행이 생기지 않고, 기사는 계속 실제 배차를 받을 수 있다.

## 공통 규칙

- 로그인: `Authorization: Bearer <토큰>`. 승객, 기사, 운영자 토큰을 구분한다.
- 시각: UTC, 초까지, 끝에 `Z`. ID와 좌표 예시는 모두 가짜다.
- 모든 응답은 아래 모양이다. 이 뒤의 예시는 `data`만 적는다.

```json
{
  "status_code": 200,
  "timestamp": "2027-03-01T12:00:00Z",
  "path": "/api/v1/driver/zone-recommendations/current",
  "message": "추천 조회를 완료했습니다.",
  "data": null,
  "error": null
}
```

모든 API에 공통인 오류:

| HTTP | `error` | 언제 |
|---|---|---|
| 400 | `INVALID_REQUEST` | 형식이 틀림. `Idempotency-Key`가 없거나 UUID가 아님 |
| 401 | `UNAUTHORIZED` | 로그인하지 않았거나 만료됨 |
| 403 | `PERMISSION_DENIED` | 운영자 권한이 없음 |
| 409 | `IDEMPOTENCY_KEY_REUSED` | 같은 키로 다른 내용을 보냄 |

`Idempotency-Key`를 받는 API는 기존 규칙을 따른다.

- 같은 키와 같은 내용: 처음 **성공한** 응답을 그대로 준다. 그 뒤에 상태가 바뀌었어도 같다.
- 실패한 요청: 저장하지 않는다. 같은 키로 다시 보내면 새로 판단한다.

## 기사

### 현재 추천 조회

`GET /api/v1/driver/zone-recommendations/current`

- **권한**: 기사. 본인의 열린 근무에 온 추천만 본다.
- **요청**: 없음.
- **응답**: `OFFERED`나 `ACCEPTED`인 추천 한 건.

```json
{
  "recommendation_id": "zrc_example1",
  "status": "OFFERED",
  "expires_at": "2027-03-01T12:00:30Z",
  "pickup_zone": {
    "pickup_zone_id": "zone_example_east",
    "name": "동문 앞",
    "lat": 37.5,
    "lng": 127.0
  },
  "reasons": ["행사 종료 뒤 승차 수요 예상"],
  "expected_people": null,
  "distance_meters": 1800,
  "drive_seconds": 420,
  "is_replay": true
}
```

| 값 | 가져올 곳 |
|---|---|
| `pickup_zone.pickup_zone_id`, `name` | `zone_recommendations.zone_id`, `zones.name` |
| `pickup_zone.lat`, `lng` | `planning_targets.vehicle_point`. 도로 구간은 `zones.location`과 다를 수 있다. `plan_id`와 `candidate_id`로 찾는다 |
| `expected_people` | 계획에는 팀 수만 있고 사람 수가 없어 `null` |
| `is_replay` | `zone_recommendations.replay_id`가 있으면 `true` |

- **추천이 없을 때**: 200과 `data: null`. 404를 주지 않는다. 앱은 404를 "서버에 이 기능이 없음"으로 본다.
- **오류**: 공통 오류만.
- **다시 보냈을 때**: 읽기만 하므로 몇 번 불러도 된다. 그때의 최신 상태를 준다.

### 추천 응답

`POST /api/v1/driver/zone-recommendations/{recommendation_id}/responses`

- **권한**: 기사. 본인이 받은 추천만.
- **요청**: `Idempotency-Key` 필수.

```json
{ "decision": "ACCEPT" }
```

`decision`은 `ACCEPT`나 `DECLINE`이다. 내부 함수는 `ACCEPTED`, `DECLINED`를 받으므로 API가 바꿔 넘긴다.

- **응답**:

```json
{ "recommendation_id": "zrc_example1", "status": "ACCEPTED" }
```

| HTTP | `error` | 언제 |
|---|---|---|
| 404 | `RECOMMENDATION_NOT_FOUND` | 없거나 다른 기사의 추천. 둘을 구분해 알려 주지 않는다 |
| 409 | `RECOMMENDATION_EXPIRED` | 답할 시간이 지남 |
| 409 | `RECOMMENDATION_CLOSED` | 통제, 실제 배차, 근무 종료 등으로 끝남. 이미 반대로 답한 경우도 같다 |

- **다시 보냈을 때**
  - 같은 키: 처음 성공한 응답.
  - 새 키, 같은 답: 상태가 그대로면 같은 결과로 성공한다. 수락한 뒤 추천이 끝났으면 `RECOMMENDATION_CLOSED`.
  - 새 키, 반대 답: `RECOMMENDATION_CLOSED`. 수락한 뒤 거절로 바꿀 수 없다.
- 거절하거나 답하지 않은 기사에게는 5분 동안 다시 추천하지 않는다.
- 기사 앱은 30초가 지나면 자동으로 `DECLINE`을 보낸다. 서버의 시한도 30초라 `RECOMMENDATION_EXPIRED`가 돌아올 수 있다. 앱은 이 오류를 정상 종료로 처리한다.

### 추천 이벤트

추천이 생기거나 끝나면 해당 근무에 `zone.recommended`를 보낸다. 앱은 내용을 믿지 않고 현재 추천을 다시 조회한다.

```json
{ "recommendation_id": "zrc_example1" }
```

## 승객

**운행이 확정되기 전** 약속한 승차 지점이 막혔을 때만 쓴다. 확정된 뒤에는 이미 있는 `GET /api/v1/customer/calls/{call_id}/pickup-alternatives`와 배차 제안 응답을 쓴다.

### 승차 지점 변경 조회

`GET /api/v1/customer/calls/{call_id}/pickup-hold`

- **권한**: 승객. 그 호출의 일행.
- **요청**: 없음.
- **응답**:

```json
{
  "call_id": "call_example1",
  "status": "RECONSENT_REQUIRED",
  "version": 3,
  "current": {
    "candidate_id": "east-1",
    "pickup_zone_id": "zone_example_east",
    "name": "동문 앞",
    "lat": 37.5,
    "lng": 127.0
  },
  "alternative": {
    "candidate_id": "west-1",
    "pickup_zone_id": "zone_example_west",
    "name": "서문 앞",
    "lat": 37.501,
    "lng": 126.999
  },
  "can_respond": true
}
```

| `status` | 뜻 | 승객이 할 일 |
|---|---|---|
| `HELD` | 약속이 그대로임 | 없음 |
| `RECONSENT_REQUIRED` | 지점이 막힘. `alternative`가 `null`이면 대신할 곳이 없음 | 수락 또는 거절. 대신할 곳이 없으면 거절만 |
| `PAUSED` | 거절했거나 답하지 않아 멈춤 | **미정** |

- `can_respond`는 일행 대표이고 `RECONSENT_REQUIRED`일 때만 `true`다.
- 저장된 변경 내용이 없으면 200과 `data: null`.

| HTTP | `error` | 언제 |
|---|---|---|
| 404 | `CALL_NOT_FOUND` | 없거나 본인 일행의 호출이 아님 |

- **다시 보냈을 때**: 읽기만 한다. 최신 상태를 준다.

### 승차 지점 변경 응답

`POST /api/v1/customer/calls/{call_id}/pickup-hold/responses`

- **권한**: 승객. 일행 대표만.
- **요청**: `Idempotency-Key` 필수. `version`은 조회에서 본 값이다.

```json
{ "version": 3, "decision": "ACCEPT" }
```

`decision`은 `ACCEPT`나 `DECLINE`이다. 내부의 `EXPIRE`는 서버만 쓴다.

- **응답**:

```json
{
  "call_id": "call_example1",
  "status": "HELD",
  "version": 4,
  "current": {
    "candidate_id": "west-1",
    "pickup_zone_id": "zone_example_west",
    "name": "서문 앞",
    "lat": 37.501,
    "lng": 126.999
  },
  "alternative": null,
  "can_respond": false
}
```

거절하면 `status`는 `PAUSED`이고 `current`는 원래 지점이다.

| HTTP | `error` | 언제 |
|---|---|---|
| 403 | `NOT_CALL_REPRESENTATIVE` | 일행이지만 대표가 아님 |
| 404 | `CALL_NOT_FOUND` | 없거나 본인 일행의 호출이 아님 |
| 404 | `PICKUP_HOLD_NOT_FOUND` | 물어본 변경이 없음 |
| 409 | `STATE_VERSION_CONFLICT` | 그사이 대체 지점이 바뀌었거나 이미 답함. 다시 조회한다 |
| 409 | `PICKUP_ALTERNATIVE_CLOSED` | 대체 지점도 막힘. 다시 조회한다 |
| 409 | `PICKUP_CHANGE_NOT_AVAILABLE` | 운행이 확정됐거나 호출이 끝남 |

- **다시 보냈을 때**: 같은 키면 처음 성공한 응답. 새 키로 같은 답을 보내면 버전이 이미 올라 `STATE_VERSION_CONFLICT`.

## 운영자

읽기는 `TRIP_READ`, 바꾸기는 `EVENT_WRITE`를 제안한다. 지금 `EVENT_WRITE`는 `ADMIN` 역할에만 있다. 바꾸는 API는 모두 작업 이력(`audit_logs`)에 남긴다.

### 지점 목록 조회

`GET /api/v1/admin/planning/places?event_venue_id=venue_example`

- **권한**: `TRIP_READ`
- **응답**: 고정 지점(`SITE`)과 도로 구간(`CURB`).

```json
{
  "items": [
    {
      "place_id": "east-1",
      "kind": "SITE",
      "event_venue_id": "venue_example",
      "area_id": "A",
      "pickup_zone_id": "zone_example_east",
      "name": "동문 앞",
      "permission": "SIM_ONLY",
      "policy_revision": 1,
      "is_policy_current": true,
      "open_bay_count": 2,
      "valid_from": "2027-03-01T00:00:00Z",
      "valid_to": null
    }
  ]
}
```

| HTTP | `error` | 언제 |
|---|---|---|
| 404 | `EVENT_VENUE_NOT_FOUND` | 행사장이 없음 |

- **다시 보냈을 때**: 읽기만 한다.

### 고정 지점 등록

`POST /api/v1/admin/planning/sites`

- **권한**: `EVENT_WRITE`
- **요청**: `Idempotency-Key` 필수. `zones`, `bays`, 배차 정책은 먼저 있어야 한다.

```json
{
  "candidate_id": "east-1",
  "event_venue_id": "venue_example",
  "area_id": "A",
  "pickup_zone_id": "zone_example_east",
  "walk_point": { "lat": 37.50005, "lng": 127.00002 },
  "approach_heading": 90,
  "side": "right",
  "lane": "동쪽길",
  "waiting_people": 40,
  "valid_from": "2027-03-01T00:00:00Z",
  "valid_to": null
}
```

새 지점은 항상 `SIM_ONLY`로 저장한다. 요청에 `permission`을 받지 않는다. `policy_revision`은 서버가 지금 배차 정책의 번호를 넣는다.

- **응답**: 201과 목록의 한 줄과 같은 모양.

```json
{
  "place_id": "east-1",
  "kind": "SITE",
  "event_venue_id": "venue_example",
  "area_id": "A",
  "pickup_zone_id": "zone_example_east",
  "name": "동문 앞",
  "permission": "SIM_ONLY",
  "policy_revision": 1,
  "is_policy_current": true,
  "open_bay_count": 2,
  "valid_from": "2027-03-01T00:00:00Z",
  "valid_to": null
}
```

| HTTP | `error` | 언제 |
|---|---|---|
| 404 | `EVENT_VENUE_NOT_FOUND` | 행사장이 없음 |
| 404 | `PICKUP_ZONE_NOT_FOUND` | 승차장이 없거나 다른 행사장의 것 |
| 409 | `PICKUP_POLICY_NOT_READY` | 배차 정책이 없음 |
| 409 | `PLANNING_PLACE_ALREADY_EXISTS` | 같은 번호가 있거나 그 승차장을 이미 씀 |

- **다시 보냈을 때**: 같은 키면 처음 성공한 응답. 새 키로 같은 내용을 보내면 `PLANNING_PLACE_ALREADY_EXISTS`.

### 정차 허용 상태 변경

`PUT /api/v1/admin/planning/places/{place_id}/permission`

- **권한**: `EVENT_WRITE`
- **요청**: `policy_revision`은 운영자가 확인한 배차 정책 번호다. `reason`에는 확인한 근거를 적는다.

```json
{
  "permission": "APPROVED",
  "policy_revision": 1,
  "reason": "현장 표지판 확인"
}
```

`APPROVED`는 정차 허용을 확인했을 때만 쓴다. `BLOCKED`로 바꾸면 계획 워커가 약 1초 안에 그 지점의 추천을 수락한 것까지 닫는다.

- **응답**:

```json
{ "place_id": "east-1", "permission": "APPROVED", "policy_revision": 1 }
```

| HTTP | `error` | 언제 |
|---|---|---|
| 404 | `PLANNING_PLACE_NOT_FOUND` | 지점이 없음 |
| 409 | `POLICY_REVISION_CONFLICT` | 확인한 뒤 배차 정책이 바뀜 |

- **다시 보냈을 때**: 같은 상태로 다시 보내면 바꾸지 않고 200을 준다. 작업 이력도 더 남기지 않는다.

### 계획 현황 조회

`GET /api/v1/admin/planning/status?event_venue_id=venue_example` — **구현함** (`planning/admin_api.py`)

- **권한**: `TRIP_READ`. 기사, 차량, 승객 ID는 주지 않는다.
- **응답**: 지금 공개된 마지막 계획. 기사 추천과 같은 대수다.

```json
{
  "computed_at": "2027-03-01T12:00:00Z",
  "valid_until": "2027-03-01T12:02:00Z",
  "is_expired": false,
  "basis": "FORECAST",
  "unknown_cell_count": 0,
  "idle_taxi_count": 7,
  "unplaced_team_count": 1,
  "targets": [
    {
      "slot_at": "2027-03-01T12:10:00Z",
      "pickup_zone_id": "zone_example_east",
      "name": "동문 앞",
      "lat": 37.5,
      "lng": 127.0,
      "team_count": 6,
      "people_count": 11,
      "capacity": 8,
      "target_count": 6,
      "secured_count": 2,
      "pending_count": 2,
      "short_count": 2
    }
  ]
}
```

- `basis`: `FORECAST`는 예측과 실제 호출, `CALLS_ONLY`는 실제 호출만으로 세운 계획이다. `unknown_cell_count`는 예측을 모르는 격자·구간의 수다.
- `idle_taxi_count`: 이 계획이 고른 승차장 가운데 한 곳에라도 구간이 시작하기 전에 닿을 수 있고, 열린 추천이 없는 빈 차. **계획을 만든 순간**의 값이라 그 뒤에 추천이 끝나거나 차의 상태가 바뀌어도 다음 계획까지 그대로다. 추천할 차를 고르는 것과 같은 도착 시간으로 센다. 방금 추천을 거절해 5분 동안 새 추천을 받지 않는 차도 들어간다. 도착 시간을 모르는 차는 세지 않는다. 고른 승차장이 없는 계획은 잴 곳이 없어 `null`이다. 0대라는 뜻이 아니다.
- `short_count` = 목표 − 확보 − 제안 중. 저장된 값이 아니라 계산한다.
- `secured_count`와 `pending_count`는 **계획을 만든 순간**의 값이다. 그 뒤의 수락과 거절은 다음 계획에 들어간다.
- `targets`에 없는 승차장은 이 계획이 일행을 배정하지 않은 곳이다. 수요가 없다는 뜻이 아니다. 통제되거나 자리가 모자라 빠질 수도 있으므로, 태울 곳을 찾지 못한 일행은 `unplaced_team_count`로 본다.
- 계획이 없거나 마지막 구간이 끝났으면 200과 `data: null`.

| HTTP | `error` | 언제 |
|---|---|---|
| 404 | `EVENT_VENUE_NOT_FOUND` | 행사장이 없음 |

- **다시 보냈을 때**: 읽기만 한다. 계획을 다시 계산하거나 추천을 보내지 않는다.

## 이미 있는 것과 만들 것

### 이미 있는 내부 함수

| 함수 | 하는 일 | API에서 쓸 곳 |
|---|---|---|
| `planning.supply.ledger.respond` | 본인 추천인지, 통제, 배차를 확인하고 답을 저장 | 기사 응답 |
| `planning.supply.calls.answer` | 버전과 대체 지점을 확인하고 승객의 답을 저장. 본인 확인은 하지 않음 | 승객 응답 |
| `planning.supply.calls.save_review` | 계획을 만든 뒤 승객에게 물을 내용을 저장. 계획을 저장할 때마다 불림 | 승객 조회의 자료 |
| `planning.supply.ledger.apply_controls` | 통제된 지점의 추천을 닫음 | 상태를 `BLOCKED`로 바꾼 뒤 워커가 실행 |
| `core.idempotency.once` | 같은 요청을 한 번만 처리 | 기사·승객 응답, 지점 등록 |
| `core.permissions.allowed`, `core.audit.audit` | 운영자 권한 확인, 작업 이력 | 운영자 API |
| `dispatch.repository.emit` | 근무나 호출에 이벤트를 남김 | `zone.recommended` |

### 새로 만들 것

- 계획 현황 조회를 뺀 이 문서의 API 주소 7개와 입력·출력 모양.
- 기사 본인의 열린 추천 한 건을 읽는 함수.
- 추천을 만들고 닫을 때 `zone.recommended`를 남기는 코드.
- 호출의 변경 내용과 지점 이름을 읽는 함수, 일행과 대표 확인.
- 승객이 답하지 않았을 때 `EXPIRE`를 실행하는 코드. 지금은 부르는 곳이 없다.
- 지점 등록, 상태 변경, 목록을 읽는 함수.

### 만들 때 주의할 것

- `ledger.respond`는 추천을 닫은 기록을 **커밋한 뒤** 오류를 낸다. `once` 안에서 부르면 오류 때 그 기록도 취소된다. 1초마다 도는 워커가 다시 닫지만, 처리 순서를 정하고 시험해야 한다.
- `calls.answer`는 호출이 확정되거나 끝났으면 `CALL_ENDED`, 대체 지점을 쓸 수 없으면 `CLOSED`로 알린다. API는 이 둘을 다른 오류 코드로 옮긴다.
- `calls.answer`가 남은 자리를 셀 때, 만료된 동승이 정차 칸을 아직 잡고 있거나 묻는 사이 다른 동승이 성립하면 실제보다 적게 센다. 도로 구간의 정차 칸 수도 보지 않는다. 이 함수를 API에 잇기 전에 고친다(#533).
- `calls.answer`는 계획의 약속만 바꾼다. **실제 배차의 승차 지점은 바뀌지 않는다.** 배차에 반영하는 연결이 없으면 승객에게 "변경됐다"고 보여 줄 수 없다.
- PR #520의 승차장 길 안내는 `zones.location`으로 간다. 도로 구간 추천은 그 위치와 다르고 진입 방향도 넘기지 않아, 다른 곳이나 길 건너편으로 안내할 수 있다.
- `SIM_ONLY`는 추천만 막는다. 실제 배차는 이 상태를 보지 않는다.

### 보안 위험

| 위험 | 막는 방법 |
|---|---|
| 남의 추천이나 호출을 조회하거나 답함 | 로그인한 사용자로 DB에서 본인 확인. 없는 것과 남의 것은 같은 404 |
| 늦은 답으로 막힌 지점에 감 | 저장 직전에 통제, 시각, 배차를 다시 확인 |
| 승객이 보지 못한 지점에 동의함 | 조회 때 본 `version`이 다르면 거절 |
| 확인하지 않은 도로를 승인함 | 등록은 항상 `SIM_ONLY`, 승인은 따로 하고 근거를 이력에 남김 |
| 운영 현황으로 사람을 추적함 | 대수만 주고 기사, 차량, 승객 ID를 빼기 |

## 미정

1. `zone_recommendations`에는 배분(`allocation_id`)으로 만든 추천도 담을 수 있다. 내부 함수 `ledger.respond`는 둘 다 받는다. 기사 API도 둘 다 다룰지.
2. `expected_people`을 계속 `null`로 둘지, 팀 수를 따로 줄지.
3. 도로 구간까지 길 안내할 때 좌표와 진입 방향을 어떻게 넘길지.
4. 수락한 추천을 기사가 취소할 수 있게 할지.
5. 승객이 답할 시한. 저장할 칼럼도 없다.
6. `PAUSED`가 된 승객이 다시 시작하는 방법과, 호출을 취소로 볼지.
7. 승객의 답을 실제 배차의 승차 지점에 반영하는 방법.
8. 승객에게 변경을 알리는 이벤트 이름과 푸시 여부.
9. 도로 구간 등록·수정, 고정 지점 수정·삭제 API. `candidate_id`와 구간 번호가 겹치지 않게 하는 방법.
10. 두 운영자가 동시에 고칠 때의 충돌 처리. 지점 표에는 버전이나 수정 시각 칼럼이 없다.
11. 정차 허용 근거와 승인 시각을 지점 표에 저장할지, 작업 이력에만 남길지.
12. 지점 관리에 `EVENT_WRITE`를 쓸지, 새 권한을 만들지.
13. 통제를 입력하는 운영자 API. 지금은 `zone_controls`를 읽는 코드만 있다.
14. 현황에 계획 뒤의 수락·거절을 실시간으로 더할지.
