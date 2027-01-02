# 폴더 구조 초안 (`services/`, `apps/`, `web/`)

> **상태: 초안.** `services/`는 이 구조로 옮겼다. `apps/`와 `web/`은 아직 코드가 없다. 휴대폰·에뮬레이터 실행과 iOS 빌드는 확인하지 않았다.

기능별로 폴더를 나눠서 담당자끼리 같은 파일을 고치는 일을 줄인다.

- ✅ 지금 있다
- 🔜 그 기능을 개발할 때 만든다. 빈 폴더를 미리 만들지 않는다

## `services/` (FastAPI)

```text
services/
├─ api.py                 ✅ 실행 파일: 앱 생성, 라우터 연결
├─ realtime.py            ✅ 실행 파일: WebSocket 서버
├─ worker_match.py        ✅ 실행 파일: 30초마다 매칭 호출
├─ worker_predict.py      ✅ 실행 파일: 1분마다 DB를 읽어 예측하고 저장
├─ worker_outbox.py       ✅ 실행 파일: 저장된 이벤트를 Redis로 발행, 알림을 휴대폰 푸시로 전송
├─ worker_payments.py     ✅ 실행 파일: 끝난 운행 정산, 재확인·환불 처리
├─ worker_plan.py         🔜 실행 파일: 통제 반영과 승차 지점 계획. 배포에서는 잠실 한 곳만 맡는다
│
├─ core/                  공통 코드
│  ├─ config.py           ✅ 환경 변수, DB 주소
│  ├─ redis.py            ✅ Redis 연결, 키 이름
│  ├─ db.py               ✅ DB 연결 풀
│  ├─ metrics.py          ✅ 모니터링 지표
│  ├─ http.py             ✅ 응답·오류 형식
│  ├─ auth.py             ✅ 앱별 토큰과 세션 검사
│  ├─ passwords.py        ✅ 비밀번호 저장·확인
│  ├─ permissions.py      ✅ 운영자 역할별 권한
│  ├─ audit.py            ✅ 운영자 작업 이력 저장
│  ├─ idempotency.py      ✅ 중복 요청 방지
│  └─ outbox.py           ✅ 놓치면 안 되는 이벤트 저장·발행
│
├─ rides/                 동승 신청·확정
│  ├─ router.py           ✅ 신청·확정 주소
│  ├─ schemas.py          ✅ RideRequest
│  └─ service.py          ✅ 신청·확정 처리, SQL
├─ reservations/          ✅ 일반·모범 당일 예약, 변경, 취소. 칸 점유를 적는 reservations 표와 다르다
├─ matching/              조 편성
│  ├─ rules.py            ✅ 편성 규칙
│  └─ service.py          ✅ 임시 확보, 조 제안
├─ prediction/            혼잡 예측
│  ├─ live.py             ✅ DB의 호출 → 분 자료 → 예측 (워커가 부른다)
│  ├─ city.py             ✅ 서울시 실시간 도시데이터
│  ├─ router.py, views.py ✅ 승객·기사가 보는 승차장 현황과 예측
│  └─ 나머지              ✅ 구역별 5분·10분 예측. docs/forecast.md 참고
│
├─ accounts/              계정과 로그인
│  ├─ router.py           ✅ 승객·기사·운영자 주소
│  ├─ schemas.py          ✅ 요청 형식
│  ├─ customer.py         ✅ 승객 가입·로그인·내 정보·탈퇴
│  ├─ driver.py           ✅ 기사 가입·로그인
│  ├─ operator.py         ✅ 운영자 로그인
│  ├─ sessions.py         ✅ 세션, 로그인 횟수 제한, 약관
│  ├─ phone.py            ✅ 문자 인증 (SOLAPI)
│  └─ kakao.py            ✅ 카카오 로그인
├─ saved_places/          ✅ 즐겨찾는 장소, 최근 이용 장소
├─ dispatch/              🔜 기사 위치, 배차 수락
├─ planning/              🔜 행사 뒤 승차 지점과 필요한 차량 수, 빈 차 사전 이동 추천. docs/pickup-planning.md 참고
├─ fares/                 ✅ 요금 분할과 정산. docs/payments.md 참고
├─ payments/              ✅ 결제, 재확인, 카드 변경, 이중 결제 신고, 환불, 쿠폰·포인트. calls.py(호출 담당이 부르는 함수), finalized.py(요금 확정 이벤트), pg.py(가짜) / portone.py(진짜)
├─ places/                ✅ 장소 검색 (카카오 로컬)
├─ notifications/         ✅ 알림 목록·설정, Android 푸시(FCM)
├─ backoffice/            운영자 조회
│  ├─ router.py           ✅ 기사 검색과 이력, 운행 상세, 작업 이력 주소
│  ├─ schemas.py          ✅ 조회 조건
│  └─ service.py          ✅ 조회 SQL
│
├─ migrations/            ✅ Alembic
├─ tools/                 ✅ simulator.py, loadtest.py, create_operator.py
└─ tests/                 ✅ test_*.py
```

### 규칙

- **실행 파일 6개는 제자리에 둔다.** `k8s/`와 `docker-compose.yml`이 `api:app`, `worker_match.py` 같은 이름으로 실행한다. 옮기거나 이름을 바꾸면 배포 설정도 같이 바꿔야 한다.
- 기능 폴더는 `router.py`(주소) → `service.py`(처리) 순서로 부르고, 입력·응답 모델이 있으면 `schemas.py`에 둔다. 필요 없는 파일은 만들지 않는다.
- 여러 기능이 같이 쓰는 코드만 `core/`에 둔다.
- **API 주소는 `/api/v1/...`로 하고, `APIRouter(prefix="/api/v1")`에 적는다.** `include_router(..., prefix="/api/v1")`에 적으면 요청 지표의 `path`에서 그 부분이 빠져 대시보드에 다르게 나온다.
- `/api/health`는 그대로 둔다. ALB, `k8s/`, 배포 워크플로가 이 주소로 상태를 확인한다.

지금 주소(`/api/requests`, `/api/groups/{gid}/confirm`)를 `/api/v1/`로 바꾸는 것은 다른 PR로 한다. `docker-compose.yml`의 `API_URL`, `tools/`의 두 파일, `loadtest/scenarios/rider_rush.js`, 테스트, README를 같이 고친다.

## `apps/` (React Native + Expo)

가입·로그인까지 있다(✅). 🔜는 아직 없고, 화면 이름은 디자인이 정해지면 맞춘다. 실행과 규칙은 [apps/README.md](../apps/README.md).

```text
apps/
├─ package.json              ✅ 앱 2개와 공통 코드를 묶는 설정 (workspaces)
│
├─ passenger/                승객 앱
│  ├─ app.json               ✅ 앱 이름, 권한
│  └─ src/
│     ├─ app/                화면 = 주소 (Expo Router)
│     │  ├─ _layout.tsx      ✅ 로그인해야 볼 수 있는 화면 구분
│     │  ├─ index.tsx        ✅ 로그인, 🔜 지도, 혼잡도
│     │  ├─ kakao.tsx, link.tsx  ✅ 카카오 로그인, 기존 계정 연결
│     │  ├─ signup/          ✅ 가입 3단계와 완료
│     │  ├─ me/              ✅ 내 정보, 번호 바꾸기, 요금 결제, 탈퇴
│     │  ├─ request.tsx      🔜 목적지 입력, 동승 신청
│     │  ├─ group/[id].tsx   🔜 조 제안, 동의, 확정
│     │  └─ trip/[id].tsx    🔜 탑승, 요금
│     ├─ features/           기능별 화면 부품과 로직
│     │  ├─ auth/            ✅
│     │  ├─ pay/             ✅ 카드 등록 창 (휴대폰 IssueCard.tsx, 브라우저 IssueCard.web.tsx)
│     │  ├─ ride-request/    🔜
│     │  ├─ group/           🔜
│     │  └─ trip/            🔜
│     └─ components/         🔜 승객 앱에서만 쓰는 공통 UI
│
├─ driver/                   기사 앱
│  ├─ app.json               ✅
│  └─ src/
│     ├─ app/
│     │  ├─ _layout.tsx      ✅
│     │  ├─ index.tsx        ✅ 로그인, 🔜 근무 시작·종료
│     │  ├─ signup.tsx, kakao.tsx  ✅ 회원가입, 카카오 로그인과 계정 연결
│     │  ├─ offer/[id].tsx   🔜 배차 수락·거절
│     │  └─ trip/[id].tsx    🔜 승차 구역, 경로, 운행 완료
│     ├─ features/
│     │  ├─ auth/            ✅
│     │  ├─ shift/           🔜 근무 상태
│     │  ├─ location/        🔜 백그라운드 위치 전송
│     │  ├─ offer/           🔜
│     │  └─ trip/            🔜
│     └─ components/         🔜
│
└─ packages/shared/          두 앱이 같이 쓰는 코드
   ├─ metro.js               ✅ 앱 묶기 설정, 브라우저로 볼 때 서버 연결
   └─ src/
      ├─ api.ts              ✅ 서버 호출, 토큰 갱신
      ├─ session.ts          ✅ 토큰 저장
      ├─ hooks.ts            ✅ 버튼 처리, 멱등키
      ├─ ui.tsx              ✅ 버튼, 입력란, 색상
      └─ realtime.ts         🔜 WebSocket 연결, 재연결
```

### 규칙

- `src/app/`에는 화면 연결만 두고, 로직은 `features/`에 둔다.
- `packages/shared/`에는 두 앱이 **실제로 같이 쓰는 것만** 옮긴다. 처음부터 넣지 않는다.
- **React 버전을 `apps/package.json`에서 고정한다.** 고정하지 않으면 workspaces와 Expo Router를 같이 쓸 때 React가 19.3.0과 19.3.1 두 개 설치되어 `expo-doctor`가 실패한다. Expo 버전을 올릴 때 같이 올린다.

  ```json
  "overrides": { "react": "19.3.0", "react-dom": "19.3.0" }
  ```

- 키와 토큰을 코드에 적지 않는다. 저장소가 공개이고, 앱에 넣은 값은 사용자가 꺼내 볼 수 있다.

## `web/` (관리자 웹, React + Vite)

운영자 로그인과 권한 보기까지 있다. `apps/` 밖에 따로 둔다. 실행은 [web/README.md](../web/README.md).

```text
web/
├─ package.json
├─ vite.config.ts            base: "/admin/"
├─ index.html
└─ src/
   ├─ main.tsx, App.tsx      ✅ 로그인 상태, 메뉴
   ├─ pages/                 ✅ 화면
   ├─ features/              🔜 기능별 화면 부품과 로직
   ├─ components/            🔜 공통 UI
   └─ api/                   ✅ 서버 호출
```

### 규칙

- 빌드한 파일은 `api`가 `/admin`으로 보여 준다. ALB는 `/admin*`을 이미 `api`로 보낸다(`infra/env/alb.tf`).
- 관리자 API는 `services/admin/`에 두고 주소는 `/api/v1/admin/...`으로 한다. 권한은 화면이 아니라 서버에서 검사한다.
