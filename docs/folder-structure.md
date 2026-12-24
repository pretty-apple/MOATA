# 폴더 구조 초안 (`services/`, `apps/`, `web/`)

> **상태: 초안.** 팀이 합의하면 확정한다. 아직 이 구조로 옮기지 않았다. 임시 폴더에서 옮겨 본 결과는 PR #11 리뷰에 있다. 휴대폰·에뮬레이터 실행과 iOS 빌드는 확인하지 않았다.

기능별로 폴더를 나눠서 담당자끼리 같은 파일을 고치는 일을 줄인다.

- ✅ 지금 있는 코드를 옮긴다
- 🔜 그 기능을 개발할 때 만든다. 빈 폴더를 미리 만들지 않는다

## `services/` (FastAPI)

```text
services/
├─ api.py                 ✅ 실행 파일: 앱 생성, 라우터 연결만
├─ realtime.py            ✅ 실행 파일: WebSocket 서버
├─ worker_match.py        ✅ 실행 파일: 30초마다 매칭 호출
├─ worker_predict.py      ✅ 실행 파일: 1분마다 예측 호출
│
├─ core/                  공통 코드
│  ├─ config.py           ✅ 환경 변수, DB 주소 (common.py에서)
│  ├─ redis.py            ✅ Redis 연결, 키 이름 (common.py에서)
│  ├─ db.py               ✅ DB 연결 풀 (api.py에서)
│  └─ metrics.py          ✅ 모니터링 지표
│
├─ rides/                 동승 신청·확정
│  ├─ router.py           ✅ 신청·확정 주소
│  ├─ schemas.py          ✅ RideRequest
│  └─ service.py          ✅ 신청·확정 처리, SQL
├─ matching/              조 편성
│  ├─ rules.py            ✅ 편성 규칙 (matching.py에서)
│  └─ service.py          ✅ 임시 확보, 조 제안 (worker_match.py에서)
├─ prediction/            혼잡 예측
│  └─ service.py          ✅ predict() (worker_predict.py에서)
│
├─ auth/                  🔜 카카오 로그인, JWT
├─ dispatch/              🔜 기사 위치, 배차 수락
├─ fares/                 🔜 요금 분할
├─ places/                🔜 장소 검색, 길찾기
├─ notifications/         🔜 Expo 푸시
├─ admin/                 🔜 백오피스 API
│
├─ migrations/            ✅ 그대로 (Alembic)
├─ tools/                 ✅ simulator.py, loadtest.py
└─ tests/                 ✅ test_*.py
```

### 규칙

- **실행 파일 4개는 제자리에 둔다.** `k8s/`와 `docker-compose.yml`이 `api:app`, `worker_match.py` 같은 이름으로 실행한다. 옮기거나 이름을 바꾸면 배포 설정도 같이 바꿔야 한다.
- 기능 폴더는 `router.py`(주소) → `service.py`(처리) 순서로 부르고, 입력·응답 모델이 있으면 `schemas.py`에 둔다. 필요 없는 파일은 만들지 않는다.
- 여러 기능이 같이 쓰는 코드만 `core/`에 둔다.
- **API 주소는 `/api/v1/...`로 하고, `APIRouter(prefix="/api/v1")`에 적는다.** `include_router(..., prefix="/api/v1")`에 적으면 요청 지표의 `path`에서 그 부분이 빠져 대시보드에 다르게 나온다.
- `/api/health`는 그대로 둔다. ALB, `k8s/`, 배포 워크플로가 이 주소로 상태를 확인한다.

### 옮길 때 같이 고칠 것

- 파일들의 `import` 경로 (`migrations/env.py`의 `common` 포함)
- `docker-compose.yml`의 `simulator`, `loadtest` 실행 경로
- `tests/`에서 코드를 찾도록 pytest 설정, `test_migrations.py`의 `alembic.ini` 경로
- `test_config.py`의 `test_routes_have_prefix`: `include_router`로 붙인 주소는 `app.routes`에 바로 나오지 않아 실패한다(FastAPI 0.168.4). `set(api.app.openapi()["paths"])`로 읽게 바꾼다

동작은 바꾸지 않고 옮기기만 하는 PR로 따로 올린다. 여러 명이 기능 개발을 시작하기 전에 한다.

지금 주소(`/api/requests`, `/api/groups/{gid}/confirm`)를 `/api/v1/`로 바꾸는 것은 다른 PR로 한다. `docker-compose.yml`의 `API_URL`, `simulator.py`, `loadtest.py`, `loadtest/scenarios/rider_rush.js`, 테스트, README를 같이 고친다.

## `apps/` (React Native + Expo)

아직 코드가 없다. 아래는 전부 🔜이고, 화면 이름은 디자인이 정해지면 맞춘다.

```text
apps/
├─ package.json              앱 2개와 공통 코드를 묶는 설정 (workspaces)
│
├─ passenger/                승객 앱
│  ├─ app.config.ts          앱 이름, 권한, 카카오 키 설정
│  └─ src/
│     ├─ app/                화면 = 주소 (Expo Router)
│     │  ├─ _layout.tsx
│     │  ├─ login.tsx
│     │  ├─ index.tsx        지도, 혼잡도
│     │  ├─ request.tsx      목적지 입력, 동승 신청
│     │  ├─ group/[id].tsx   조 제안, 동의, 확정
│     │  └─ trip/[id].tsx    탑승, 요금
│     ├─ features/           기능별 화면 부품과 로직
│     │  ├─ auth/
│     │  ├─ ride-request/
│     │  ├─ group/
│     │  └─ trip/
│     └─ components/         승객 앱에서만 쓰는 공통 UI
│
├─ driver/                   기사 앱
│  ├─ app.config.ts
│  └─ src/
│     ├─ app/
│     │  ├─ _layout.tsx
│     │  ├─ login.tsx
│     │  ├─ index.tsx        근무 시작·종료
│     │  ├─ offer/[id].tsx   배차 수락·거절
│     │  └─ trip/[id].tsx    승차 구역, 경로, 운행 완료
│     ├─ features/
│     │  ├─ auth/
│     │  ├─ shift/           근무 상태
│     │  ├─ location/        백그라운드 위치 전송
│     │  ├─ offer/
│     │  └─ trip/
│     └─ components/
│
└─ packages/shared/          두 앱이 같이 쓰는 코드
   └─ src/
      ├─ api/                서버 호출, 요청·응답 타입
      ├─ realtime/           WebSocket 연결, 재연결
      ├─ auth/               토큰 저장·갱신
      └─ ui/                 버튼, 색상, 글꼴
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

아직 코드가 없다. 아래는 전부 🔜이다. `apps/` 밖에 따로 둔다.

```text
web/
├─ package.json
├─ vite.config.ts            base: "/admin/"
├─ index.html
└─ src/
   ├─ main.tsx
   ├─ pages/                 화면
   ├─ features/              기능별 화면 부품과 로직
   ├─ components/            공통 UI
   └─ api/                   서버 호출
```

### 규칙

- 빌드한 파일은 `api`가 `/admin`으로 보여 준다. ALB는 `/admin*`을 이미 `api`로 보낸다(`infra/env/alb.tf`).
- 관리자 API는 `services/admin/`에 두고 주소는 `/api/v1/admin/...`으로 한다. 권한은 화면이 아니라 서버에서 검사한다.

### 만들 때 같이 고칠 것

- 이미지 빌드: 지금은 `docker build services`라서 `web/`이 이미지에 들어가지 않는다. `Dockerfile`, `docker-compose.yml`, `ci.yml`, `deploy.yml`을 같이 바꾼다
- `deploy.yml`의 `paths`에 `web/**` 추가. 없으면 `web/`만 바뀌었을 때 배포되지 않는다
