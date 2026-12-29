# C 담당 남은 API 계획

**목표:** 노션 API 명세서에서 김태규가 담당인 API 중 아직 없는 것을 만든다. 서버를 먼저 만들고 화면은 그다음에 연결한다.

**기준:** 노션 API 명세서의 각 API 페이지. 운행 규칙과 팀 합의는 `2026-12-28-trip-operations.md`를 따른다. 명세와 코드가 다르면 멈추고 사용자에게 묻는다.

## 사용자 결정 (2026-12-28)

1. 두 묶음씩 동시에 진행한다. 같은 파일을 고치는 묶음은 함께 하지 않는다.
2. 서버 API를 먼저 만들고, 화면은 나중에 한다.
3. 윤종휘와 공동인 8개 중 체크인 2개를 C가 만든다. 문제 해결 2개는 API를 B가, 안에서 쓰는 함수를 C가 만든다. 나머지 4개는 B에게 부탁한다(답변 대기).

## 순서

| 순서 | 묶음 | API | 먼저 필요한 것 |
|---|---|---|---|
| 1차 | 가. 승차 | `GET /customer/calls/{call_id}/boarding`, `GET .../boarding-info`, `POST·GET .../check-ins` | 없음 |
| 1차 | 나. 운영자 운행 | `GET /admin/trips`, `GET /admin/trips/{trip_id}/parties`, `GET /admin/pools`, `GET /admin/pools/{pool_id}` | 없음 |
| 2차 | 다. 안전 | `POST /customer/calls/{call_id}/share-links`, `DELETE /customer/share-links/{share_id}`, `POST .../safety-events`, `POST .../non-boarding-reports` | 정산할 때 신고를 보고 청구를 보류하는 E의 변경(#170, #174). 이 변경 없이 신고 API를 배포하지 않는다 |
| 2차 | 라. 분실물 | `GET /admin/lost-items`, `POST /admin/lost-item-pairs`, `POST .../{pair_id}/unlink`, `POST .../{pair_id}/handover` | 없음. 승객 분실 접수는 #158 |
| #151 머지 뒤 | 마. 기사 앱 연결 | 이미 만든 도착·출발·하차·종료·중단 | #151 |
| 마지막 | 바. 운행 경로 | `GET /customer/trips/{trip_id}/route` | 차량 위치를 받아 저장하는 서버(담당 미정) |
| 마지막 | 사. 목적지 변경 | `PATCH /customer/trips/{trip_id}/destination` | 출발부터 달린 거리를 얻는 방법, E의 요금 함수 |
| B와 함께 | 아. 출발 전 문제 해결 | `services/trips/recovery.py` 함수, `/start`의 남은 인원 출발 확인 | B의 `recovery-options`·`recovery-decisions` |
| 팀 결정 뒤 | 자. 미탑승 처리의 남은 부분 | `POST /driver/calls/{call_id}/no-show` | 승객이 불참을 알리는 API와 저장할 칸. 명세에 없다 |

가는 `boarding/router.py`를, 나는 `backoffice/router.py`를 고친다. 다·라는 라우터 파일을 새로 만들어 `api.py`에 연결하므로 1차가 합쳐지기 전에도 시작할 수 있다. 실제 운행을 만드는 #91이 합쳐질 때까지 테스트용 운행으로 확인한다.

## 명세서 대조 (담당 39개)

| 상태 | API |
|---|---|
| 끝남 (10) | 운행 상세, 진행 중인 호출, 경로·예상 요금(#116), 탑승 확인, 하차, 도착, 출발, 종료, 중단, 호출 상세(#128 열림) |
| 일부 남음 (1) | 미탑승 처리 |
| 이 계획에서 만듦 (18) | 가 4, 나 4, 다 4, 라 4, 바 1, 사 1 |
| E가 만듦 (4) | 문의 접수·목록·상세(#158), 예약 상세(#159) |
| B에게 부탁 (4) | 진행 중인 배차, 도착 예정 시각 공유, 메시지 조회·보내기 |
| B가 API, C가 함수 (2) | 문제 해결 방법 조회·선택 |

경로·예상 요금은 코드가 있지만 노션에는 "시작 전"으로 남아 있다. 노션은 사용자 허락 없이 고치지 않는다.

## 가. 승차의 규칙

- 권한과 배정은 `boarding/current.py`의 방식을 쓴다. 없는 호출 404 `CALL_NOT_FOUND`, 일행이 아니면 403 `NOT_CALL_MEMBER`, 배정이 없으면 409 `ASSIGNMENT_NOT_READY`다(명세에 없지만 기존 승차 API와 같다).
- `boarding`은 같은 차의 남은 승객을 모두 준다. 우리 일행은 이름 그대로, 다른 일행은 첫 글자와 `*`다. `CHECKED_IN`·`PIN_VERIFIED`·`RECHECK`는 `WAITING`으로 준다. 이미 떠난 일행(`left_at`)은 뺀다. PIN 확인은 우리 일행의 값이다.
- `boarding-info`에는 본인을 넣지 않는다. 좌석을 저장하는 코드가 없어 두 API 모두 `seat`는 `null`일 수 있다.
- 체크인의 인원은 우리 일행만 센다. 처음 누른 시각을 유지한다. 좌표는 저장하지 않고 거리로 막지 않는다. `WAITING`인 승객은 `CHECKED_IN`으로 바꾼다. 탑승·하차·미탑승한 승객이 누르면 아무것도 저장하지 않는다.
- 승차장이 바뀌면 이전 체크인은 보이지 않고, 상태가 이미 `CHECKED_IN`이어도 새 제안에 다시 체크인할 수 있다. 이벤트 키에 `trip_id`, `proposal_id`, `participant_id`를 넣는다.
- 조회는 한 시점의 값만 읽는다(`repeatable read`). 기사 도착 전 `boarding_deadline_at`은 `null`이다.
- `passenger.checked_in`은 같은 차의 일행과 기사에게 보낸다. 다른 일행의 이벤트에는 `trip_id`만 넣는다. 이 이벤트는 기사 근무의 `state_version`을 올린다. 도착과 출발은 옛 버전이면 409로 거절되므로, 기사 앱은 이벤트를 받을 때, 실시간 연결이 다시 될 때, 409를 받을 때 운행 상세를 다시 읽는다.

## 나. 운영자 운행의 규칙

- 합승은 일행이 2팀 이상인 제안이다. `pool_id`는 `pool_` 뒤에 첫 제안 ID의 `prop_` 다음 부분을 붙인다. `kind = 'CHANGE'`인 제안은 `prior_proposal_id`를 따라 같은 합승으로 묶는다. 운행이 있으면 그 운행의 `final_proposal_id`에서, 없으면 가장 나중 제안에서 내용을 읽는다. 순서는 `prior_proposal_id` 연결로, 갈라졌으면 `dispatch_events.event_no`로 정한다.
- 운행이 있으면 운행 상태가 우선이다. 변경 제안이 거절돼도 원래 운행이 계속되면 `MATCHED`다. 확정됐지만 운행이 아직 없으면 `MATCHED`이고 `trip_id`와 `matched_at`은 `null`이다.
- 상태: 확정 전 제안은 `PROPOSED`, 확정되고 운행이 끝나지 않았으면 `MATCHED`, 운행이 `COMPLETED`면 `COMPLETED`, 운행이 `CANCELED`·`INTERRUPTED`거나 운행 없이 제안이 닫혔으면 `CLOSED`다.
- `proposed_at`은 그 합승의 가장 이른 `dispatch_events.created_at`, `matched_at`은 `trips.assigned_at`이다. 기록이 없으면 `null`이고 목록 맨 뒤에 둔다.
- 대표 동의는 `matching.repository.DECISION`으로 지금 제안 버전의 응답만 인정한다. 아니면 `decision`과 `replied_at`이 `null`이다.
- 동승 시간은 서로 다른 일행이 함께 타고 있던 실제 시간이다. 세 팀이 겹쳐도 한 번만 센다. 미탑승 승객은 빼고, 필요한 승하차 시각이 없으면 `null`이다.
- 두 상세 조회는 기존 운행 상세처럼 열람 기록을 남긴다.

## 다. 안전의 규칙

- 공유 링크는 본인의 현재 승차 기록에 만든다. 호출이 `CONFIRMED`·`BOARDED`이고 본인이 내리거나 미탑승 처리되지 않았어야 한다. 아니면 409 `SHARE_NOT_ALLOWED`다. 유효한 링크가 있으면 그대로 준다. 3시간 뒤 끝난다.
- 공유 주소는 `SHARE_PAGE_URL` 뒤에 `#`과 무작위 토큰(`link_ref`)을 붙인다. 명세 예시처럼 `share_id`를 쓰면 주소를 추측할 수 있다.
- 명세에 403이 없는 공유와 미탑승 신고는 남의 것도 404로 답한다. 긴급 기록은 403 `NOT_CALL_MEMBER`다.
- 긴급 기록은 `BOARDED`인 본인만 남긴다. 아니면 409 `PASSENGER_NOT_ON_BOARD`다. 주소 변환 기능이 없어 `address`는 `null`이다. 문의를 만들지 않는다.
- 미탑승 신고는 운행이 출발한 뒤에 받는다. 종류는 `REPORT`, 분류는 `NO_SHOW`다(E와 합의). 보류할 사람은 신고자 본인이고 `case_links`의 `ride_id`도 본인 것이다. 승차 기록마다 한 번이다. 본인 분담금이 `UNPAID`이고 진행 중인 결제가 없으면 `billing_hold = true`, `settlement_status = 'ESTIMATED'`, `hold_case_id`를 저장한다. `billing_hold`만 켜면 미납으로 잡혀 새 호출을 못 한다. 그 밖에는 `is_billing_held`가 `false`다.
- 신고를 저장할 때 `trips` 줄을 먼저 `for update`로 잠근다. 정산도 같은 줄을 잠근다.
- 정산 전 신고는 E가 `settle_trip`에서 `RESOLVED`가 아닌 신고를 보고 보류한다. 확인 뒤 보류를 풀거나 0원으로 바꾸는 기능의 담당은 미정이다.

## 라. 분실물의 규칙

- 조회는 `CASE_READ`, 변경은 `CASE_WRITE`다. 명세의 응답에 `item_name`을 더한다. 물품 특징은 선택 입력이라 비어 있을 수 있다.
- 없는 접수나 종류가 다른 접수는 400 `INVALID_REQUEST`, 운행이 다르거나 없으면 422 `TRIP_MISMATCH`다.
- 연결·해제·인계 이력은 `case_events`의 `LINK`로 남긴다. 해제와 인계 종류가 표에 없고, `NOTE`는 운영자가 정정할 수 있어서다. 문의의 상태·담당자·버전은 바꾸지 않는다.
- 해제하면 두 물품이 `UNMATCHED`로 돌아가 다시 연결할 수 있다. 인계는 본인 확인이 `true`여야 하고 미래 시각은 받지 않는다.
