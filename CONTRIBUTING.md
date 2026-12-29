# CONTRIBUTING — 개발 협업 가이드

팀원들이 코드를 작성하고 GitHub에 반영할 때 지켜야 하는 공통 규칙을 정하는 문서.

핵심 원칙은 하나다. **main 브랜치에는 테스트를 통과한 코드만 들어간다.**

- 적용 대상: 팀원 5명 전원, 프로젝트의 모든 저장소(프론트엔드, 백엔드)
- 문서 상태: 초안. 다음 팀 회의에서 전원 합의 후 확정한다.
- 확정 후 규칙을 바꿀 때는 노션 [팀 컨벤션](https://app.notion.com/p/489cdce60fc7820c85908149f1edab2d) 문서에 댓글로 제안하고 팀 합의를 거친다.

## 목차

1. [브랜치 전략 및 네이밍](#1-브랜치-전략-및-네이밍)
2. [커밋 메시지 컨벤션](#2-커밋-메시지-컨벤션)
3. [PR 작성 및 Merge 규칙](#3-pr-작성-및-merge-규칙)
4. [코드 리뷰 및 승인 조건](#4-코드-리뷰-및-승인-조건)
5. [CI 통과 조건](#5-ci-통과-조건)
6. [코드 스타일](#6-코드-스타일)
7. [이슈 관리 방식](#7-이슈-관리-방식)

---

## 1. 브랜치 전략 및 네이밍

Git Flow를 5인 팀에 맞게 줄인 구조를 제안한다. 기능은 dev에 모아 검증하고, 검증을 통과한 묶음만 main으로 보낸다.

| 브랜치 | 용도 | 어디서 만드나 | 어디로 합치나 |
| --- | --- | --- | --- |
| `main` | 운영에 배포되는 코드 | - | - |
| `dev` | 기능을 모아 검증하는 통합 브랜치 (배포되지 않음) | main | main |
| `feature/{이슈번호}-{기능명}` | 기능 개발 (예: `feature/12-login`) | dev | dev |
| `fix/{이슈번호}-{내용}` | 개발 중 버그 수정 | dev | dev |
| `hotfix/{이슈번호}-{내용}` | 운영 긴급 수정 | main | main, dev 둘 다 |

- main과 dev은 직접 push 금지 (GitHub 브랜치 보호 설정)
- 모든 브랜치 이름에 GitHub 이슈 번호(예: 12)를 넣는다. 기능·작업은 feature, 버그는 fix로 만든다.
- 머지가 끝난 feature, fix 브랜치는 삭제한다.

---

## 2. 커밋 메시지 컨벤션

커밋 메시지는 아래 형식을 따른다.

```txt
type(#이슈번호): 작업 내용
```

예) `feat(#12): 로그인 추가`

### 타입 목록

| 타입 | 설명 |
| --- | --- |
| `feat` | 새로운 기능 추가 |
| `fix` | 버그 수정 |
| `docs` | 문서 수정 (코드 변경 없음) |
| `refactor` | 구조 개선 (기능 변화 없음) |
| `test` | 테스트 관련 코드 추가/수정 |
| `chore` | 설정, 빌드, CI/CD, 의존성 등 그 외 작업 |

---

## 3. PR 작성 및 Merge 규칙

PR은 리뷰어 2명 승인과 자동 테스트(CI) 통과, 두 조건을 모두 채워야 머지할 수 있다. 머지 전에 [CodeRabbit 리뷰](#coderabbit-리뷰-필수)도 모두 처리한다.

### PR 생성 기준

- 기능 단위 작업 완료 시 PR 생성
- `dev` 브랜치 기준으로 PR 생성
- PR 하나에는 기능 하나만 담는다.
- PR을 올리기 전 dev 최신 변경사항을 반영하고, 수정 대상 공통 파일이 겹치는지 확인한다.

### PR 제목

```txt
[#이슈번호] 제목
```

예) `[#12] 로그인 기능`

### PR 내용

PR을 열면 [PR 템플릿](.github/pull_request_template.md)이 자동으로 채워진다. 항목을 지우지 말고 그대로 채운다. 해당 없는 항목은 "없음"으로 적는다.

### Merge 방식

| 방향 | 방식 |
| --- | --- |
| dev으로 갈 때 | Squash merge (커밋 하나로 합침) |
| dev에서 main으로 갈 때 | Merge commit |

### dev → main 머지

스테이징 서버는 두지 않는다. dev에 모은 기능을 로컬에서 회귀 테스트하고, 통과해야만 main에 머지한다. **main에 머지하면 운영에 자동 배포된다.**

1. feature 브랜치에서 dev으로 PR을 올리고, CI 통과와 리뷰 승인 후 머지한다. 이때는 배포되지 않는다.
2. 검증 담당이 dev 최신 코드를 로컬에서 띄워(`docker compose up --build`) 회귀 테스트를 실행한다.
3. 통과하면 dev에서 main으로 PR을 만들고, 테스트 결과를 적는다.
4. 검증 담당이 승인하면 main에 머지한다. GitHub Actions가 운영에 자동 배포한다.
5. 배포 담당이 Deploy 실행이 성공했는지 보고, 운영에서 스모크 테스트를 한다.

실패하면 이렇게 대응한다.

- 2단계 실패: main 머지를 멈추고, 이슈를 등록한 뒤 fix 브랜치에서 고친다.
- 5단계 실패: 직전 버전으로 즉시 되돌리고([롤백 방법](docs/cicd-handoff.md#되돌리기-롤백)), hotfix 브랜치에서 고친다.

---

## 4. 코드 리뷰 및 승인 조건

- 리뷰어 **최소 2명 승인 후 merge**
- 본인 PR은 본인이 승인하지 않는다.
- 리뷰어는 코드와 테스트를 확인한 뒤 PR을 승인한다.
- 리뷰 코멘트 반영 후 merge 진행
- main 머지는 검증 담당이 승인한다.

### CodeRabbit 리뷰 (필수)

모든 PR은 팀원 승인과 별도로 CodeRabbit 리뷰를 받고, 지적을 처리한 뒤에 머지한다.

- PR을 올리면 CodeRabbit이 자동으로 리뷰한다. 리뷰가 끝나기 전에는 머지하지 않는다.
- 지적은 하나도 빠짐없이 확인한다. 맞으면 고치고, 고치지 않을 때는 이유를 답글로 남긴다.
- 리뷰가 달리지 않았거나 건너뛰었다면 PR에 `@coderabbitai review`라고 댓글을 달아 요청한다.
- CodeRabbit 리뷰는 팀원 승인 2명에 포함하지 않는다.
- 리뷰 기준은 [.coderabbit.yaml](.coderabbit.yaml)에 있다.

### PR 체크리스트

- [ ] 함수·변수·파일 이름이 언어별 컨벤션과 공통 도메인 용어에 맞는가?
- [ ] 같은 기능을 중복 구현하지 않았는가?
- [ ] API 필드·타입·상태값이 명세와 일치하는가?
- [ ] 공통 파일 변경을 관련 담당자에게 공유했는가?
- [ ] 불필요한 변경 없이 포매터를 돌렸고 테스트를 통과했는가?

---

## 5. CI 통과 조건

- GitHub Actions로 PR마다 빌드와 테스트를 자동 실행한다([ci.yml](.github/workflows/ci.yml)).
- CI가 실패하면 머지할 수 없다.
- 린트는 CI에 넣지 않는다. Python은 CodeRabbit이 리뷰할 때 Ruff로 검사해 댓글로 알려 준다. 머지를 막지는 않으므로 작성자가 확인하고 고친다.

CI에서 실행하는 검사

| 대상 | 검사 |
| --- | --- |
| 서버 | pytest(DB 포함), Docker 이미지 빌드 |
| 배포·인프라 | `k8s/`·`loadtest/` 테스트, Terraform 검사 |
| 앱 | TypeScript 타입 검사, 유닛 테스트 |
| 운영 웹 | 유닛 테스트 (빌드는 서버의 Docker 이미지 빌드에서 확인) |

### 시점별 검사

가벼운 검사는 PR마다 자동으로, 무거운 검사는 배포 시점과 주 2~3회에 몰아서 한다.

| 시점 | 실행하는 검사 | 방식 | 담당 |
| --- | --- | --- | --- |
| push 전 | 포매터·린트, 바꾼 부분의 유닛 테스트 | 로컬 | 작성자 |
| PR 생성·수정 | 빌드, 전체 유닛 테스트 | CI 자동 | 자동 |
| main 머지 전 | dev 코드로 회귀 테스트 | 로컬 (Docker Compose) | 검증 담당 |
| 주 2~3회 (예: 월·수·금) | AI 보안 분석, 전체 회귀 테스트 | 수동 | 검증 담당 |
| 운영 배포 직후 | 스모크 테스트 (핵심 기능 3개만 빠르게 확인) | 수동 | 배포 담당 |

### 유닛 테스트

- 필수 범위: 인증, 핵심 도메인 로직, 데이터 변환
- 커버리지 목표는 핵심 로직 기준 70%를 제안한다. (팀 결정 필요)
- 테스트 작성은 기능을 만든 사람이 한다.
- AI가 만든 테스트는 작성자가 읽고 이해한 뒤에만 커밋한다.

---

## 6. 코드 스타일

React Native(Expo 개발용 빌드)와 FastAPI(Python)에서 팀원마다 이름과 구현 방식이 달라지는 것을 방지한다. 아래 규칙은 팀 컨벤션 초안이며 합의 후 적용한다.

### 6.1 공통 원칙

- 이름은 영어로 작성하며, 역할과 동작을 명확히 표현한다. `data`, `temp`, `handleData`, `process`처럼 의미가 불분명한 이름은 지양한다.
- 같은 개념에는 팀 전체가 같은 단어를 사용한다. 예: 승객은 `passenger`로 통일하고 `rider`, `customer`와 혼용하지 않는다.
- 함수는 동사 + 대상, 변수는 명사, Boolean은 is / has / can / should로 시작한다.
- 숫자에는 단위를 명시한다. 예: `distanceMeters` / `distance_meters`, `etaSeconds` / `eta_seconds`, `fareAmountKrw` / `fare_amount_krw`.
- 식별자는 항상 대상명을 붙인다. 예: `passengerId`, `driverId`, `tripId`. 여러 ID가 있는 문맥에서 `id`만 쓰지 않는다.
- 다른 기능의 코드를 복사해 새 공통 함수를 만들기 전에 기존 구현을 검색한다. 공통 코드의 이름·시그니처 변경은 사용처와 함께 수정하고 사전에 공유한다.

### 6.2 승객·기사 앱 — React Native / Expo (TypeScript 기준 제안)

**포매팅**

- Prettier + ESLint 사용, 세미콜론 사용, 문자열 싱글 쿼트, 들여쓰기 4칸(스페이스), 줄바꿈 LF.
- 포매터와 린트 설정은 저장소에서 공통 관리한다. 개인 IDE 설정으로 변경하지 않는다.
- TypeScript 타입을 명시하고 `any` 사용은 지양한다. 컴포넌트 Props 및 API 응답 타입을 정의한다.

**네이밍**

| 대상 | 규칙 | 예시 |
| --- | --- | --- |
| 변수·함수 | camelCase | `passengerId`, `createRideRequest()` |
| 컴포넌트·화면 | PascalCase | `PickupZoneCard`, `DriverDispatchScreen` |
| 타입·인터페이스 | PascalCase | `TripStatus`, `CreateRideRequestPayload` |
| 커스텀 Hook | use + PascalCase | `useDriverLocation()`, `useTripStatus()` |
| 이벤트 콜백 Props | on + 동작 | `onCancelPress`, `onTripComplete` |
| 이벤트 핸들러 | handle + 동작 | `handleCancelPress()`, `handleTripComplete()` |
| Boolean | is / has / can / should | `isLoading`, `hasAccepted`, `canCancel` |
| 상수 | UPPER_SNAKE_CASE | `MAX_PASSENGER_COUNT` |
| 스타일 | camelCase | `styles.pickupCard`, `styles.container` |
| 파일 | 컴포넌트는 PascalCase.tsx, 일반 모듈은 camelCase.ts | `PickupZoneCard.tsx`, `dispatchApi.ts`, `useTripStatus.ts` |
| 기능 디렉터리 | kebab-case | `ride-request/`, `shift/` |
| 테스트 파일 | 대상 파일명.test.ts(x) | `dispatchApi.test.ts` |

**구현 규칙**

- Expo Router를 채택하는 경우 라우트 파일명은 해당 라우팅 규칙을 우선한다. 예: `index.tsx`, `_layout.tsx`, `[tripId].tsx`.
- 화면과 UI 컴포넌트는 TSX, API·유틸리티·타입 등의 비UI 코드는 TS로 구분한다.
- 승객·기사 전용 화면은 역할이 구분되도록 명명한다. 예: `PassengerTripScreen` / `DriverTripScreen`.
- 화면에서 직접 HTTP 요청을 작성하지 않고 기능별 API 모듈을 통해 호출한다. API 함수와 UI 이벤트 핸들러의 이름을 구분한다.
- 일반 컴포넌트와 유틸리티는 named export를 기본으로 하되, 프레임워크가 default export를 요구하는 라우트는 예외로 한다.
- iOS·Android 공통 코드를 기본으로 하고, 플랫폼별 처리가 필요한 경우에만 `.ios.tsx`, `.android.tsx` 등으로 분리한다.

### 6.3 백엔드 — FastAPI / Python

**포매팅**

- PEP 8 기준: 들여쓰기 4칸(스페이스), 세미콜론 사용하지 않음.
- Ruff(format + lint) 사용을 제안한다. 기본 문자열 스타일은 더블 쿼트, 줄 길이 최대 88자로 통일한다. 프론트엔드 Prettier 규칙과 별도로 관리한다.
- 함수 인자와 반환값, Pydantic 요청·응답 모델에 타입 힌트를 작성한다.
- 함수 이름의 앞에 async를 붙이지 않는다. 실제 비동기 I/O를 수행하는 함수는 `async def`로 선언하고 호출 시 `await`를 사용한다.

**네이밍**

| 대상 | 규칙 | 예시 |
| --- | --- | --- |
| 함수·변수·파라미터 | snake_case | `create_ride_request()`, `driver_id` |
| 클래스·Pydantic 모델 | PascalCase | `TripService`, `RideRequestCreate`, `RideRequestResponse` |
| Boolean | is_ / has_ / can_ / should_ | `is_available`, `can_cancel` |
| 상수·Enum 멤버 | UPPER_SNAKE_CASE | `MAX_PASSENGER_COUNT`, `TripStatus.IN_PROGRESS` |
| 비공개 내부 함수 | _snake_case | `_calculate_detour()` |
| 모듈·파일·패키지 | snake_case | `worker_match.py`, `matching/` |
| 예외 클래스 | PascalCase + Error | `TripNotFoundError` |
| 테스트 파일·함수 | test_ 접두사 | `test_dispatch.py`, `test_accept_dispatch()` |

**구현 규칙**

- API 라우터는 요청 검증·응답 처리, 서비스는 도메인 로직, 데이터 접근 모듈은 DB 조회·저장에 집중하도록 분리한다.
- 기능별 모듈 내부에서 겹치는 함수명은 역할에 따라 구분한다. 예: 라우터 `create_ride_request`, 서비스 `create_ride_request`, 저장소 `insert_ride_request`. 서로 다른 모듈을 import할 때는 출처가 명확하도록 모듈 또는 명시적 alias를 사용한다.
- 동기 DB·외부 API 호출을 async 함수에서 직접 블로킹하지 않도록 사용 라이브러리에 맞춰 처리한다.

### 6.4 함수명 통일 규칙 (앱 ↔ 서버)

| 동작 | React Native | FastAPI/Python |
| --- | --- | --- |
| 단건 조회 | `getTrip()` | `get_trip()` |
| 목록 조회 | `listTrips()` | `list_trips()` |
| 생성 | `createRideRequest()` | `create_ride_request()` |
| 수정 | `updatePickupZone()` | `update_pickup_zone()` |
| 삭제 | `deleteRideRequest()` | `delete_ride_request()` |
| 입력·조건 검증 | `validateRideRequest()` | `validate_ride_request()` |
| 배차 수락 | `acceptDispatch()` | `accept_dispatch()` |
| 배차 거절 | `rejectDispatch()` | `reject_dispatch()` |
| 운행 시작·완료 | `startTrip()`, `completeTrip()` | `start_trip()`, `complete_trip()` |
| 경로 조회 | `getRoute()` | `get_route()` |
| 요금 계산 | `calculateFare()` | `calculate_fare()` |
| 동승 요청 취소 | `cancelRideRequest()` | `cancel_ride_request()` |
| 기사 위치 갱신 | `updateDriverLocation()` | `update_driver_location()` |

- get은 단건, list는 목록, create는 생성, update는 수정, delete는 실제 삭제에 사용한다.
- cancel / accept / reject / start / complete는 상태가 변경되는 도메인 동작이다. 상태 변경을 단순 delete 또는 update로 표현하지 않는다.
- calculate는 계산, validate는 유효성 검증, find는 조건에 맞는 대상을 탐색하는 동작에 사용한다.
- 역할이 다른 함수는 목적어를 명시한다. 예: `cancelRideRequest()`와 `cancelTrip()`은 서로 다른 의미다.

### 6.5 공통 도메인 용어 사전 (제안)

| 한국어 | 표준 용어 | 사용 예시 |
| --- | --- | --- |
| 승객 | passenger | `passenger_id` |
| 기사 | driver | `driver_id` |
| 동승 요청 | ride_request | `ride_request_id` |
| 동승 매칭 | ride_matching | `match_passengers()` |
| 일행 | ride_group | `ride_group_id` |
| 배차 | dispatch | `dispatch_id` |
| 운행 | trip | `trip_id` |
| 승차 위치 | pickup | `pickup_location` |
| 승차 구역 | pickup_zone | `pickup_zone_id` |
| 하차 위치 | dropoff | `dropoff_location` |
| 경로 | route | `route_id` |
| 도착 예정 시간 | eta | `eta_seconds` (남은 초) |
| 요금 | fare | `fare_amount_krw` |
| 정산 | settlement | `settlement_id` |
| 결제 | payment | `payment_id` |
| 혼잡도 | congestion | `congestion_level` |

- 위 용어는 예시 초안이다. ERD·API 명세에서 이미 확정한 용어가 있다면 이를 우선하며, 사전과 코드 전체를 동일하게 맞춘다.
- 배차(dispatch), 동승 매칭(ride_matching), 운행(trip), 정산(settlement)은 서로 다른 개념으로 구분한다.
- 같은 상태값을 팀원마다 문자열로 만들지 않는다. 도메인별 상태 Enum과 상태 전이 규칙을 공통 정의한다. 예: 운행 상태와 배차 상태를 별도로 관리한다.

### 6.6 API 계약 및 데이터 네이밍

- API 경로는 버전 + 복수형 리소스 이름을 기본으로 한다. 예: `GET /api/v1/trips/{trip_id}`, `POST /api/v1/ride-requests`. 실제 경로는 API 명세에서 확정한다. 배포 상태 확인용 `/api/health`는 버전을 붙이지 않는다.
- 요청·응답 JSON, 쿼리·경로 파라미터는 snake_case로 통일한다. 앱 내부는 camelCase로 사용하고 API 경계에서만 명시적으로 변환한다. 예: `trip_id` → `tripId`.
- Pydantic 요청·응답 모델 및 OpenAPI 명세를 API 계약의 기준으로 삼는다. 앱의 DTO/타입은 이를 기준으로 작성하고, 가능하면 명세에서 생성한다.
- Enum의 JSON 값은 대문자 UPPER_SNAKE_CASE로 통일한다. 예: `IN_PROGRESS`; 동일한 값을 양쪽에서 사용한다.
- 날짜·시간은 시간대가 포함된 ISO 8601 형식(서버 저장·전송 기준 UTC), 거리 m, 소요시간 초, 금액 원(KRW 정수)을 기본으로 제안한다.
- API 오류 형식, HTTP 상태 코드, 인증 헤더, nullable 여부는 각자 만들지 않고 공통 API 명세에서 결정한다. 오류 식별 코드는 예: `TRIP_NOT_FOUND`, `DISPATCH_ALREADY_ACCEPTED`처럼 고정한다.
- 배차 수락·취소·운행 상태 변경 등 여러 앱이 공유하는 변경 API는 상태 전이와 중복 요청 처리 방식을 서버에서 정의한다.
- API의 경로·필드·타입·상태값을 변경하기 전 관련 앱·백엔드 담당자에게 공유하고 명세·테스트를 함께 갱신한다.

### 6.7 파일 충돌 방지

- 기능별 폴더로 분리한다. 예: 승객 앱은 `features/ride-request/`, `features/trip/`; 기사 앱은 `features/offer/`, `features/trip/`; 백엔드는 `services/rides/`, `services/dispatch/`. 전체 구조는 [폴더 구조 문서](docs/folder-structure.md)를 따른다.
- 공통 파일(라우터 등록, 앱 라우팅, API 클라이언트, 공통 타입·Enum, 환경 설정, DB 모델·마이그레이션, 락파일 등)은 담당자를 정하고 수정 전 공유한다.
- API 클라이언트, 위치 처리, 요금 계산처럼 여러 기능에서 사용하는 로직은 하나의 기준 구현을 유지한다. 기능별로 중복 구현하지 않는다.
- 승객·기사 앱에서 같은 데이터를 사용할 때 공통 DTO·타입 정의를 재사용한다. 앱별 표현 차이는 별도 UI 모델에서 처리한다.
- 새 의존성 설치, 파일명 변경 및 공통 포매팅 설정 변경은 사전에 공유한다. 대규모 정리·포매팅 변경은 기능 PR과 분리한다.

---

## 7. 이슈 관리 방식

이슈는 이 저장소의 [GitHub Issues](https://github.com/pretty-apple/MOATA/issues)로 관리한다.

1. 모든 작업은 이슈를 만든 뒤에 시작한다. 이슈에는 담당자(Assignees)를 정한다.
2. 작업 브랜치는 해당 이슈 번호를 넣어 `dev`에서 만든다. (운영 긴급 수정인 hotfix는 `main`에서 만든다.)
3. PR의 "관련 이슈"에 `#12`처럼 번호를 적는다. 그러면 이슈 화면에 PR이 연결되어 보인다.
4. PR이 `dev`에 머지되면 **작성자가 이슈를 직접 닫는다.** `Closes #12`로 자동으로 닫히는 것은 기본 브랜치(`main`)로 가는 PR뿐이다.

| 위치 | 형식 | 예시 |
| --- | --- | --- |
| 이슈 제목 | `[type] 제목` | `[feat] 로그인 화면 구현` |
| 브랜치 | `feature/{이슈번호}-{기능명}` | `feature/12-login` |
| 커밋 | `type(#이슈번호): 작업 내용` | `feat(#12): 로그인 추가` |
| PR 제목 | `[#이슈번호] 제목` | `[#12] 로그인 기능` |

- 이슈 제목은 무엇을 하는지 알 수 있게 명확하게 쓴다. 예) `[feat] 로그인 화면 구현`, `[fix] 캘린더 스크롤 오류`
- 이슈 제목의 type은 [커밋 타입](#타입-목록)과 같은 것을 쓴다.
- 이슈와 PR은 번호를 함께 쓰므로 서로 번호가 다르다. 브랜치, 커밋, PR 제목에는 **이슈 번호**를 쓴다.
- 이슈 하나에는 기능이나 버그 하나만 담는다.
- 버그 이슈에는 `bug` 라벨을 붙이고 재현 방법, 기대 결과와 실제 결과, 스크린샷을 적는다.
- 저장소가 공개이므로 이슈에 비밀번호, API 키, 개인정보를 적지 않는다.
