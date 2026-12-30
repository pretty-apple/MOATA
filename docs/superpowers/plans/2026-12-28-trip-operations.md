# C 담당 운행 기능 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 승차장 도착부터 운행 종료까지 실제로 저장하고, 기사·승객·운영자 화면을 그 기록에 연결한다.

**Architecture:** 배차(B)가 만든 운행을 받아 C가 도착, 출발, 하차, 종료, 중단을 저장한다. 상태 변경, 버전 증가, 이벤트 저장은 한 트랜잭션이다. 요금을 나누는 계산은 정산(E)이 맡고, C는 미터 금액과 구간, 탑승자를 넘긴다.

**Tech Stack:** Python 3.12, FastAPI, PostgreSQL, Redis, Expo(TypeScript), React(Vite)

**기준:** 노션 API 명세서, 비즈니스 규칙 정의서, 실시간 통신 명세서. 명세와 코드가 다르면 멈추고 사용자에게 묻는다.

## 순서

| 단계 | 만드는 것 | 화면 | 먼저 필요한 것 |
|---|---|---|---|
| 1 | 기사 운행 서버: 도착, 출발, 하차, 종료, 중단 | D07, D09~D11, D17 | 없음. 합의 끝 |
| 2 | 기사 앱을 실제 운행에 연결 | D07~D11, D17 | 1단계, B의 `GET /driver/trips/{trip_id}` |
| 3 | 체크인, 운행 경로 조회, 단독 운행 목적지 변경 | P11, P12 | 1단계, E의 예상 요금 함수, `trip.destination_changed` 합의 |
| 4 | 보호자 공유 시작·종료, 긴급 화면 기록 | P16 | 없음 |
| 5 | 운행·합승 검색, 일행 조회, 분실물 연결·인계 | O05, O12 | 없음. 승객 분실 신고 API는 담당 확인 |

단계마다 이슈와 PR을 따로 만든다. 2~5단계의 상세 Task는 앞 단계가 끝난 뒤, 화면이 있는 단계는 피그마를 확인한 뒤 쓴다. 합의가 늦어지면 4·5단계를 먼저 할 수 있다. 순서를 바꿀 때는 사용자에게 묻는다.

**하지 않는 것:** D20 길 위 합류(명세서에서 1차 제외), 내비 3단계 더 빠른 길(이 작업 뒤), 배차와 매칭, 요금 분담 계산, 결제.

## 사용자 결정 (2026-12-28)

1. 기사 운행 서버부터 한다. PR #90은 `dev`에 합쳐졌다.
2. 승차 지점 100m 안이면 도착으로 인정한다. 기사가 버튼을 눌러야 하고, GPS만으로 도착 처리하지 않는다.
3. 공동 담당 API는 체크인 2개(`GET`·`POST /customer/calls/{call_id}/check-ins`)만 맡는다. 나머지는 팀에 담당을 확인한다. 단, 8번의 대표 이어받기는 C가 만든다.
4. 운행 중 목적지 변경을 포함한다. 명세상 **일반 단독 운행만** 된다. 같이 타는 중이면 403 `POOL_DESTINATION_LOCKED`다.
5. 내비 3단계는 이 작업 뒤로 미룬다.
6. 위치 오차(`accuracy_meters`)가 50m 이하일 때만 도착을 인정한다. 50m는 되고 50m를 넘으면 안 된다. 서버는 명세에 있는 422 `TOO_FAR_FROM_PICKUP`을 준다.
7. 기사 앱은 2단계에서 오차가 50m를 넘으면 요청을 보내지 않고 "GPS 신호를 찾는 중"을 보여 주며, 오차가 줄면 버튼을 다시 켠다. 실제 승차장에서 휴대폰으로 확인한다.
8. 대표가 안 왔으면 1단계에서는 출발을 막는다. 대표 이어받기(`recovery-decisions`의 `TAKE_OVER_REPRESENTATIVE`)는 C가 3단계에서 만든다. 라우터와 다시 찾기, 무료 취소는 B가 만든다(합의 17). 남은 인원의 출발 확인도 이 API와 함께 만들며, 1단계의 출발은 대표만 확인한다.
9. 현재 정차에서 예정보다 먼저 내리는 것을 허용한다. 먼저 내린 승객의 요금은 원래 목적지까지 간 것과 같게 한다. C는 실제 내린 곳과 원래 정차를 저장하고, 요금 계산은 E가 한다. 확정 규칙 FEE-03(실제로 탄 구간만 낸다)과 다르므로 팀 확인이 필요하다.

## 팀 합의 (2026-12-28 답변 반영)

| # | 누구 | 결정 |
|---|---|---|
| 1 | B | `dispatch.repository.emit`을 같이 쓴다. 버전 증가와 이벤트 저장을 함께 하므로 따로 올리지 않는다 |
| 2 | B | `dispatch.repository.lock` → 운행 → 호출 → 근무 → 예약 순으로 잠근다. 같은 종류는 ID 순이다. 길찾기 같은 계산은 잠그기 전에 끝낸다 |
| 3 | B | `stop_sequence`는 `trip_stops.sequence`다. 승차 1, 첫 하차 2, 그다음 3, 4다. 명세 예시의 첫 하차 1과 다르다 |
| 4 | B | 도착 `OCCUPIED`, 출발 `RELEASED`를 C가 저장한다. 승차 정차의 `arrived_at`은 B가 미탑승 판정에 쓴다 |
| 5 | B | `GET /driver/trips/{trip_id}`는 B가 우선해서 만든다. 날짜는 미정이다 |
| 6 | B | 단독도 Trip을 만든다. 목적지 변경은 `calls.mode = 'SOLO'`이고 차종이 `MEDIUM`일 때만 된다 |
| 7 | B | 목적지를 바꿀 때 C가 끝나지 않은 하차 정차를 고친다. `stop_id`와 승객 연결은 유지한다. `trip.destination_changed`는 실시간 명세에 추가 합의가 필요하다 |
| 8 | E | 승객별로 나누는 계산은 E가 한다. C는 구간(그 구간만의 금액, `rider_count`, `CLOSED`)과 승객의 승차·실제 하차 정차, 상태를 저장한다. 인원과 승하차 기록이 다르면 정산이 멈춘다 |
| 9 | E | E가 `trip_id`를 받아 `{call_id: 금액}`을 주는 함수를 만든다. 그전에는, 또는 계산에 실패하면 `fare_krw`는 `null`이고 운행은 종료한다. 상한 때문에 합계가 총액보다 작을 수 있다 |
| 10 | E | `trip.ended`에 `trip_id`, 종료 상태, `ended_at`, 최종 미터 금액, 구간별 금액과 탑승자, 중단 사유와 그때 타고 있던 승객을 넣는다. 정산은 이벤트가 아니라 DB 기록으로 한다 |
| 11 | E | 중단 위치를 `trip_stops`에 저장해 마지막 구간을 닫는다 |
| 12 | E | 목적지 변경 총액은 지금까지의 미터 금액 + 남은 거리·시간 요금이다. 함수는 E가 만들고, 확인 화면과 변경 API가 같은 함수를 쓴다. 미터 금액이 없으면 C가 출발부터 달린 거리와 시간을 준다 |
| 13 | E | 새 금액이 승객이 확인한 금액보다 500원 넘게 비쌀 때만 409 `FARE_ESTIMATE_CHANGED`다. `calls.fare_est`에는 둘 중 작은 금액을 넣고, 단독은 `calls.agreed_cap`을 비운다 (2026-12-30 변경, `docs/payments.md`) |
| 14 | D | PR #96으로 `boarding.updated`가 `state_version`을 쓴다. C는 `boarding/passengers.py`를 고치지 않는다 |
| 15 | B | 첫 도착 때 승차 마감(`trips.boarding_deadline_at`)을 `max(예정 승차, 첫 도착) + 3분`으로 한 번만 저장한다. 예정 승차는 `proposals.pickup_at`이다. B는 배차 확정 때 `NULL`로 둔다 |
| 16 | B | ETA는 `api` 서버의 내부 API로 준다. 한 번에 기사 30명까지이고 B는 잠그기 전에 부른다. B는 `OK`인 기사만 쓴다. 1단계와 다른 이슈로 만든다 |
| 17 | B | `recovery-options`·`recovery-decisions` 라우터와 다시 찾기, 무료 취소는 B가 만든다. 대표 이어받기와 남은 인원으로 출발은 C가 함수로 만들고 B가 부른다 |
| 18 | B | 다시 찾기는 기사 도착 전까지, 상대 취소 뒤 최대 5분이다. 도착한 뒤에는 남은 인원으로 출발과 무료 취소만 된다 |

### C가 B에게 주는 함수 (제안, `services/trips/recovery.py`, 3단계)

```python
async def options(conn, trip_id: str, call_id: str, participant_id: str) -> list[str]
async def take_over_representative(conn, trip_id: str, call_id: str, participant_id: str, headcount: int, cap_krw: int | None) -> dict
async def confirm_departure(conn, trip_id: str, call_id: str, participant_id: str, headcount: int, cap_krw: int | None) -> dict
```

- `options`는 `TAKE_OVER_REPRESENTATIVE`, `DEPART_WITH_REMAINING` 중 지금 가능한 것만 준다. 나머지 둘은 B가 더한다.
- 나머지 둘은 `{call_status, representative_participant_id, state_version}`을 준다. `state_version`은 `calls.state_version`이다.
- 라우터가 할 일: 토큰과 일행 확인, `once`, 트랜잭션, 잠금(배차 공통 → 운행 → 호출), `state_version` 비교. 함수는 커밋하지 않고 이벤트와 버전 증가를 맡는다.
- `headcount`는 그 일행에서 `NO_SHOW`를 뺀 인원, `cap_krw`는 `calls.agreed_cap`이다. 다르면 409 `STATE_VERSION_CONFLICT`다.
- 이어받기는 현재 대표가 `NO_SHOW`이고 본인이 `BOARDED`일 때만 된다. 아니면 409 `RECOVERY_OPTION_UNAVAILABLE`이다. `trip_parties.current_rep_id`를 바꾸고 이전·새 대표를 `trip_events`에 남긴다. 이어받기는 출발 확인을 겸한다.
- 출발 확인은 현재 대표만 한다. 아니면 403 `NOT_CALL_REPRESENTATIVE`다. 대표는 `party_members.role`이 아니라 `current_rep_id`로 본다. 차를 출발시키지 않고 확인만 `trip_events`에 남긴다. 실제 출발은 기사가 `/start`로 한다.
- 3단계부터 `/start`는 안 온 승객이나 취소한 일행이 있으면 남은 일행마다 출발 확인을 요구한다. 마지막 변동 뒤의 확인만 유효하다. 승객 화면(P11-2)과 함께 켠다.
- 앱에는 `boarding.updated`를 보내 다시 조회하게 한다. 새 이벤트는 만들지 않는다.
- 예상 요금 계산은 E의 함수를 쓴다. C는 인원과 상한만 다시 확인한다.

2026-12-28 B의 추가 답변:

| # | 결정 |
|---|---|
| 19 | 운행 생성, 승하차 지점 저장, `HELD` → `RESERVED`는 #91에 있다. 합쳐질 때까지 테스트용 운행으로 확인한다 |
| 20 | #92 취소도 합의 2의 순서로 잠근다. 운행이 취소되면 `RESERVED`·`OCCUPIED`를 모두 푼다. 일부 일행만 취소하면 예약을 유지한다 |
| 21 | 예약 시간이 지나도 `OCCUPIED`인 차량이 우선이다. 다음 차의 칸 재배정은 B가 한다. C는 같은 칸을 다른 차량이 `OCCUPIED`로 쓰고 있으면 도착을 막는다. `reservations.end_at`은 바꾸지 않는다 |
| 22 | 전원 노쇼는 B의 공통 함수가 `CANCELED`, 칸 해제, 기사 `ONLINE`, `trip.canceled`를 처리하고 탑승 담당이 부른다. C는 출발만 `NO_PASSENGER_BOARDED`로 막는다. `trip.ended`는 내지 않는다 |

3단계 전에 정할 것: 출발부터 달린 거리를 어디서 얻을지, 확인 화면의 `route-estimates`를 누가 맡을지.

## Global Constraints

- 상태 변경, 버전 증가, `trip_events`, outbox 이벤트는 한 트랜잭션에 저장한다.
- 하차, 종료, 중단은 `core/idempotency.py`의 `once`를 쓴다. 같은 키로 다시 오면 처음 결과를 준다.
- `state_version`이 다르면 409 `STATE_VERSION_CONFLICT`다. 다른 기사는 403 `NOT_ASSIGNED_DRIVER`, 없는 운행은 404 `TRIP_NOT_FOUND`다.
- 첫 도착과 출발은 `ASSIGNED`, 하차·종료·중단은 `IN_PROGRESS`에서만 상태를 바꾼다. 아니면 도착·출발·종료는 409 `STATE_VERSION_CONFLICT`, 하차는 409 `INVALID_STOP_SEQUENCE`, 중단은 409 `INVALID_TRIP_STATUS`다. 이미 도착한 운행의 도착 재전송은 예외로 처음 도착 시각을 준다.
- 처리 시각은 필요한 행을 모두 잠근 뒤 `dispatch.repository.clock`으로 한 번 읽어 같이 쓴다.
- `emit`은 버전을 먼저 올리고 이벤트를 저장하므로, 키가 겹치면 이벤트 없이 버전만 오른다. 모든 키에 `trip_id`를 넣고, 하차는 이번에 내린 `participant_id` 중 가장 앞선 값을 더한다. 한 승객은 한 번만 내리므로 겹치지 않는다.
- `CALL` 이벤트는 그 일행 전원에게 간다. 먼저 내린 같은 일행도 받는다. 실시간 서버는 고치지 않고, 이벤트에 다른 일행의 `participant_id`, 하차지, 금액을 넣지 않는다.
- 하차 순서, 배정된 기사, 승차장, 요금 규칙은 C가 바꾸지 않는다.
- 이벤트에는 `participant_id`만 넣고 이름, 전화번호, PIN은 넣지 않는다.
- 기사 요청과 응답의 `state_version`은 모두 `shifts.state_version`이다. 중단 응답에는 명세대로 `state_version`을 넣지 않는다. 하차 응답도 같다. 탑승 확인 응답은 `calls.state_version`이라 출발 요청에 쓰면 안 된다.
- `emit`은 `CALL`과 `SHIFT`에만 쓴다. `trip.ended`는 `add_event`로 scope `TRIP`에 저장한다. 실시간 서버가 이 scope를 앱에 보내지 않으므로 다른 일행의 금액이 새지 않는다.
- 탄 인원, 처리하지 않은 승객, 다음 정차, 이벤트를 받을 일행은 `trip_parties.left_at`이 비어 있는 일행만 센다. 출발 전에 취소한 일행을 빼기 위해서다.
- 새 패키지를 추가하지 않는다. 새 코드에 설명 주석을 넣지 않는다. 표를 바꿔야 하면 먼저 묻는다.

## Review Focus

1. 하차 버튼을 두 번 누르거나 통신이 끊겨 다시 보낸다 → 구간이 한 번만 닫힌다. (Task 3)
2. 같은 곳에서 두 일행이 내린다 → 두 번째 일행이 다음 구간의 탑승자로 남지 않는다. (Task 3)
3. 종료와 중단이 동시에 온다 → 하나만 성공하고 `trip.ended`도 한 번만 나간다. (Task 4)
4. 한 일행이 아무도 안 타고 다른 일행만 출발한다 → 안 탄 일행은 `NO_SHOW`로 남고 구간 인원에서 빠진다. (Task 2)
5. 운행이 끝나는 순간 배차가 기사를 찾는다 → 끝나기 전에는 후보가 되지 않는다. (Task 4)

---

## 1단계: 기사 운행 서버 (#100)

**Files:** Create `services/trips/router.py`, `schemas.py`, `service.py`, `services/tests/test_trips.py`. Modify `services/api.py`. 테스트 데이터는 `services/tools/demo.py`와 기존 탑승 테스트의 방식을 따른다.

### Task 1: 승차장 도착

`POST /api/v1/driver/trips/{trip_id}/arrivals` `{state_version, bay_id, lat, lng, accuracy_meters}` → `{trip_id, status, arrived_at, state_version}`

- [ ] **Step 1: 실패하는 테스트.**
  - 승차 지점 99m는 200, 101m는 422 `TOO_FAR_FROM_PICKUP`이다. 다른 칸은 409 `WRONG_PICKUP_BAY`다.
  - 배정된 칸이어도 다른 운행의 예약이 그 칸에서 `OCCUPIED`면 409 `WRONG_PICKUP_BAY`에 "다른 차량이 사용 중인 정차 칸입니다."를 준다. 그 예약의 종료 시각이 지났어도 같다. 아무것도 저장하지 않는다. 그 차가 출발해 `RELEASED`가 되면 도착이 된다.
  - 성공하면 승차 정차의 `arrived_at`이 채워지고, 예약은 `OCCUPIED`, 운행은 `ASSIGNED` 그대로다.
  - 모든 일행과 기사 근무에 `driver.arrived`가 한 번씩 나간다. 도착한 뒤 다시 보내면 버전과 위치를 다시 보지 않고 처음 도착 시각을 준다. 시각, 마감, 버전, 이벤트는 그대로다. 응답의 `state_version`은 현재 값이다.
  - 예정 22:15에 22:14 도착이면 마감은 22:18, 22:16 도착이면 22:19다. 확정 때 넣은 마감이 있어도, 비어 있어도 결과가 같다.
  - `driver.arrived`에 `trip_id`, `arrived_at`, `boarding_deadline_at`을 넣는다. 승객 앱의 마감 표시가 바뀌어야 하기 때문이다.
  - 두 도착 요청이 동시에 와도 도착 시각과 마감은 하나다.
  - 도착한 뒤에는 기존 탑승 확인 API가 `DRIVER_NOT_ARRIVED`를 주지 않는다.
  - `NaN`, 범위를 벗어난 좌표, 음수 정확도는 400이다. 오차 50m는 200, 50.1m는 422 `TOO_FAR_FROM_PICKUP`이다.
- [ ] **Step 2: 구현하고 테스트를 통과시킨다.**
- [ ] **Step 3: 커밋.** `feat(#100): 승차장 도착 처리`

### Task 2: 출발

`POST /api/v1/driver/trips/{trip_id}/start` `{state_version}` → `{trip_id, status, duty_status, started_at, next_stop, state_version}`

- [ ] **Step 1: 실패하는 테스트.**
  - 한 일행이 취소해 `left_at`이 채워졌으면 그 일행은 확인 대상과 `rider_count`에서 빠지고, 남은 일행만으로 출발한다.
  - 확인하지 않은 승객이 있으면 409 `BOARDING_NOT_COMPLETED`, 아무도 안 탔으면 `NO_PASSENGER_BOARDED`다.
  - 대표가 안 탔고 새 대표가 정해지지 않았으면 `REPRESENTATIVE_NOT_CONFIRMED`다. 판정은 `boarding/passengers.py`의 `_needs_representative`와 같다. 승계 API는 3단계에서 만든다.
  - 성공하면 운행 `IN_PROGRESS`, 근무 `ON_TRIP`이고, 첫 구간이 `OPEN`이며 `rider_count`는 실제 탄 인원이다. 정차 칸 예약은 `RELEASED`다.
  - `next_stop`은 탄 승객이 내릴 첫 정차다. 안 온 승객만 내릴 정차는 건너뛴다.
  - 모든 일행과 기사에게 `trip.started`가 나간다. 동시에 두 번 보내면 구간은 하나다.
- [ ] **Step 2: 구현하고 테스트를 통과시킨다.**
- [ ] **Step 3: 커밋.** `feat(#100): 운행 출발 처리`

### Task 3: 승객 하차

`POST /api/v1/driver/calls/{call_id}/alighting` `{trip_id, stop_sequence, participant_ids, meter_total_krw}`

- [ ] **Step 1: 실패하는 테스트.**
  - 3명이 18,000 → 24,000 → 25,000원에서 한 명씩 내리면 구간은 18,000(3명), 6,000(2명), 1,000(1명)이다.
  - 같은 곳에서 두 일행이 내리면 호출별로 한 번씩 보낸다. 구간은 한 번만 닫히고, 다음 구간의 인원은 둘 다 뺀 수다. 두 번째 미터 금액이 다르면 422다.
  - 미터 금액이 이전보다 작으면 422 `INVALID_METER_TOTAL`, 정차 순서가 다르면 409 `INVALID_STOP_SEQUENCE`, 타지 않은 승객이면 409 `PASSENGER_NOT_ON_BOARD`다.
  - 현재 정차는 아직 탄 승객의 하차 정차 중 순서가 가장 빠른 곳이다. 일행이 여럿이면 모두 내릴 때까지 바뀌지 않는다.
  - 다음 정차에서 내릴 승객이 현재 정차에서 먼저 내릴 수 있다. `trip_events`에 `EARLY_ALIGHTED`를 남기고 `reason`에 원래 `dropoff_stop_id`를 넣는다. 다음 구간의 `rider_count`에서는 빠진다. 제때 내린 승객에게는 이 기록이 없다.
  - 예정된 승객이 모두 내린 뒤에도, 방금 구간을 닫은 정차에서 미터 금액이 그때와 같으면 다른 승객이 더 내릴 수 있다. 구간은 다시 닫지 않고 열린 구간의 `rider_count`만 줄인다. 열린 구간에 아무도 남지 않으면 그 구간을 지운다. 미터 금액이 다르면 차가 떠난 것으로 보고 422 `INVALID_METER_TOTAL`이다. 그보다 앞선 정차는 409 `INVALID_STOP_SEQUENCE`다.
  - 같은 호출이 같은 정차에서 두 번 나눠 내리면 `trip.stop_completed`도 두 번 저장되고, 호출과 근무의 버전이 오른 만큼 이벤트가 있다.
  - `trip.stop_completed`는 방금 내린 일행과 아직 탄 승객이 있는 일행에만 간다. 이미 모두 내린 일행에는 가지 않는다.
  - 먼저 내려서 아무도 내리지 않게 된 정차는 `next_stop`에서 건너뛴다.
  - `dropoff_stop_id`는 실제 내린 정차다. 마지막 승객이 내리면 `OPEN` 구간이 남지 않는다.
  - 내린 승객의 `share_links`가 바로 끝난다. 일행이 모두 내리면 호출이 `COMPLETED`다. 운행은 아직 `IN_PROGRESS`다.
  - 같은 키로 다시 보내면 같은 응답이고 기록은 하나다. 같은 키에 다른 내용이면 409다.
  - `trip.stop_completed`가 남은 승객, 내린 승객, 기사에게 나간다.
- [ ] **Step 2: 구현하고 테스트를 통과시킨다.**
- [ ] **Step 3: 커밋.** `feat(#100): 승객 하차 처리`

### Task 4: 종료와 중단

`POST /api/v1/driver/trips/{trip_id}/completion` `{state_version, meter_total_krw}`
`POST /api/v1/driver/trips/{trip_id}/interruption` `{state_version, reason, detail, lat, lng, meter_total_krw}`

- [ ] **Step 1: 실패하는 테스트.**
  - 탄 승객이 남아 있으면 종료는 409 `PASSENGER_STILL_ON_BOARD`다. 성공하면 운행 `COMPLETED`, 근무 `ONLINE`이다.
  - 종료의 미터 금액은 마지막 하차 금액과 같아야 한다. 모두 내린 뒤의 구간은 청구하지 않기 때문이다.
  - 중단은 `IN_PROGRESS`에서만 된다. 남은 승객만 `ALIGHTED`, 그 호출은 `COMPLETED`, 운행 `INTERRUPTED`, 근무 `OFFLINE`이고 `offline_at`이 채워진다. 먼저 내린 승객의 기록은 그대로다. 남은 승객의 `share_links`도 바로 끝난다.
  - 사유는 `VEHICLE_BREAKDOWN`, `ACCIDENT`, `ETC`만 받는다. 중단 위치는 `trip_stops`에 새 줄로 저장한다. `kind`는 `DROPOFF`, `sequence`는 마지막 다음 번호, `status`는 `INTERRUPTED`다. 표는 바꾸지 않는다. 마지막 구간의 `to_stop_id`와 남은 승객의 `dropoff_stop_id`가 이 정차다.
  - `trip.ended`에 합의 10의 값이 모두 있고, 연결된 승객·기사 앱에는 가지 않는다. 앱에는 `trip.completed`나 `trip.interrupted`만 간다.
  - 구간 금액의 합은 최종 미터 금액과 같다. `fare_krw`는 `null`이다.
  - 종료와 중단을 동시에 보내면 하나만 성공하고 `trip.ended`는 하나다.
- [ ] **Step 2: 구현하고 테스트를 통과시킨다.**
- [ ] **Step 3: 전체 확인.** 도착 → 탑승 → 출발 → 하차 2곳 → 종료를 실제 HTTP로 한 번 돌리고, 전체 서버 테스트를 통과시킨다. 운영자 운행 상세에 결과가 맞게 보인다.
- [ ] **Step 4: 커밋.** `feat(#100): 운행 종료와 중단 처리`
