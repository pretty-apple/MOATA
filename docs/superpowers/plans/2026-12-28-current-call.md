# 진행 중인 호출 조회 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 승객이 앱을 다시 열었을 때 진행 중인 호출, 제안, 운행, 승차장, 내 탑승 상태를 한 번에 돌려준다.

**Architecture:** `GET /api/v1/customer/calls/current` 하나만 만든다. 조회만 하고 아무것도 저장하지 않는다.

**Tech Stack:** Python 3.12, FastAPI, psycopg, PostgreSQL

**Spec:** 노션 API 명세서의 `/api/v1/customer/calls/current`

## Global Constraints

- 새 폴더 `services/calls/`에 만든다. `GET /calls/{call_id}`는 매칭 담당이 같은 폴더에 이어서 만든다.
- `/calls/current`는 `/calls/{call_id}`보다 먼저 등록해야 한다. 순서가 바뀌면 `current`를 호출 ID로 읽는다.
- 새 패키지, 마이그레이션, 설명 주석과 docstring을 추가하지 않는다. 배차, 매칭, 탑승, 정산 코드는 고치지 않는다.
- 장소·승차장 이름은 명세대로 준다. PIN, 사람 이름, 전화번호와 다른 일행의 ID, 하차지, 금액을 응답에 넣지 않는다.

## 정한 것

| 항목 | 결정 |
|---|---|
| 진행 중 | 본인이 `ACCEPTED`인 일행의 호출 중 `REQUESTED`·`PROVISIONAL`·`CONFIRMED`·`BOARDED`. `accounts/customer.py`의 `has_active_call`과 같다 |
| 여러 개일 때 | `BOARDED` → `CONFIRMED` → `PROVISIONAL` → `REQUESTED` 순, 같으면 최근 요청. 예약 호출이 지금 타는 호출을 가리지 않게 한다 |
| `call.destination` | 본인의 하차지(`party_members.dropoff`). `calls`에는 목적지 칸이 없다. 없으면 `null` |
| `call.headcount` | `call_conditions.headcount`. 매칭과 같은 기준이다. 조건 줄이 없으면 그 일행의 `ACCEPTED` 인원을 센다 |
| `call.state_version` | `calls.state_version`. `calls.version`이 아니다 |
| `call.wait_limit_at` | `matching/repository.py`의 계산과 같은 값 |
| `active_proposal` | 응답을 기다리는 제안(`REP_PENDING`, 마감 전)만. `{proposal_id, status, expires_at, decision}`. 없으면 `null`. 마감이 지난 제안을 여기서 닫지 않는다. `decision`은 `matching/repository.py`의 `latest_proposal`이 주는 값을 쓴다. 이 함수는 지금 버전에 한 응답만 인정한다 |
| 시각 | `server_time`과 제안 마감 판단에 같은 DB 시각 하나를 쓴다. 한 시점 읽기를 시작한 뒤 읽는다 |
| 기록이 빠졌을 때 | 운행은 있는데 예약이 없으면 `pickup`만, 본인 탑승 기록이 없으면 `my_ride`만 `null`이다. 나머지는 그대로 준다 |
| `trip` | `left_at`이 비어 있는 일행의 `ASSIGNED`·`IN_PROGRESS` 운행. 없으면 `null` |
| `pickup` | 그 운행의 예약에 연결된 정차 칸과 승차장. 출발해서 `RELEASED`여도 준다. 운행이 없으면 `null` |
| `my_ride` | 그 운행의 본인 `trip_passengers` 상태. 운행이 없으면 `null` |
| `my_share` | 항상 `null`. 명세에 형식이 없다. 정산 담당이 형식과 함수를 주면 연결한다 |

## Review Focus

1. 배정 전이라 운행이 없다 → 500이 아니라 `trip`·`pickup`·`my_ride`가 `null`이다.
2. 배차가 취소되고 다시 배정됐다 → 이전 운행이 아니라 지금 운행이 나온다.
3. 먼저 내렸지만 일행이 아직 타고 있다 → 호출이 그대로 나오고 `my_ride.status`는 `ALIGHTED`다.
4. 조회하는 사이 배정이 바뀐다 → 한 시점의 내용만 나온다.
5. 초대만 받고 수락하지 않았다 → 그 호출이 나오지 않는다.

### Task 1: 진행 중인 호출 조회

**Files:** Create `services/calls/router.py`, `services/calls/service.py`, `services/tests/test_calls.py`. Modify `services/api.py`.

**Interfaces:** Produces `calls.service.read_current(member_id: str) -> dict | None`

- [ ] **Step 1: 실패하는 테스트.**
  - 진행 중인 호출이 없으면 200과 `data: null`이다. `COMPLETED`·`CANCELED`·`UNMATCHED`·`NO_SHOW`는 나오지 않는다. 토큰이 없거나 기사 토큰이면 401이다.
  - `REQUESTED`면 `call`만 채워진다. `REP_PENDING` 제안이 있으면 `active_proposal`이 채워지고, 마감이 지났거나 `CLOSED`면 `null`이다.
  - `CONFIRMED`면 명세 예시의 모든 필드가 채워진다. `bay_name`은 `3번 칸` 형식이다.
  - Review Focus 1, 2, 3, 5와 여러 호출의 우선순위를 확인한다.
  - 두 일행이 함께 탄 운행에서 각자 자기 호출, 하차지, 탑승 상태만 받는다.
  - 조회 도중 다른 연결이 재배정을 커밋해도 `trip`·`pickup`·`my_ride`가 모두 이전 운행이거나 모두 새 운행이다. 첫 읽기 뒤에 멈춰 두고 재배정한 다음 이어서 읽게 해, 실제 PostgreSQL로 확인한다.
  - 이전 버전의 제안에 수락한 뒤 제안 버전이 오르면 `active_proposal.decision`은 `null`이다.
  - 조건 줄, 예약, 본인 탑승 기록이 각각 없어도 200이다.
  - 조회 앞뒤로 `calls.state_version`, 제안 상태, outbox 이벤트 수가 같다.
- [ ] **Step 2: 구현한다.** 여러 번 나눠 읽으면 읽기 전용 `repeatable read` 트랜잭션 하나로 읽는다. `server_time`은 DB 시각이다. `services/api.py`에 등록한다.
- [ ] **Step 3: 전체 서버 테스트를 통과시키고 실제 서버에서 HTTP로 한 번 확인한다.**
- [ ] **Step 4: 커밋.** 사용자가 말할 때만 한다.
