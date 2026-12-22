# MOATA — 서버·인프라 (1단계 로컬 세팅 초안)

v3 아키텍처(Figma "서비스 아키텍쳐")의 서버 쪽을 내 컴퓨터에서 Docker Compose로 띄운다.
AWS 계정 없이 할 수 있는 단계까지만. 각 서비스는 일부러 최소한으로만 만들었다.

## 실행

```powershell
docker compose up --build -d                              # 서버 전체
docker compose --profile sim run --rm simulator           # 가상 승객 12명이 한 바퀴
docker compose run --rm --no-deps api pytest -q           # 조 편성 규칙 테스트
docker compose down                                        # 끄기 (데이터 유지). 지우려면 -v
```

- API 문서: http://localhost:8000/docs
- 실시간: ws://localhost:8001/ws

## 한 바퀴 흐름

```
simulator ─POST /api/auth/loadtest─▶ api (가짜 로그인 → JWT. 앱은 /api/auth/kakao)
simulator ─POST /api/requests─▶ api ─▶ Postgres ride_requests + Redis 대기 풀(GEO)
                                       │ 30초마다
                              worker-match: 방향별 3~4명 조 편성
                                       │ SET hold:{id} NX EX 60  (임시 확보)
                                       ▼
                    Redis Streams "events" ─┬─▶ realtime ─WebSocket(그 조 사람에게만)─▶ simulator
                                            └─▶ worker-push ─Expo 푸시─▶ 앱 (소비자 그룹)
simulator ─POST /api/groups/{id}/confirm─▶ api ─▶ Postgres trips·trip_members (확정)
```

WebSocket은 연결 후 첫 메시지로 접속 토큰을 보낸다. 로컬 compose는 `LOADTEST_AUTH=1`이라 가짜 로그인이 열려 있다. AWS는 기본으로 꺼져 있다.

확정이 60초 안에 안 오면 hold 키가 사라지고, 그 사람은 대기 풀에 남아 있어 다음 차례에 다시 묶인다.

## v3 상자 ↔ 여기

| v3 상자 | 여기 | 상태 |
|---|---|---|
| API 서버 (FastAPI) | `services/api.py`, `auth.py`, `kakao.py` | 카카오 로그인·JWT, 신청·확정, 장소 검색(카카오 로컬), 푸시 토큰 등록 |
| 실시간 서버 (WebSocket) | `services/realtime.py` | Redis Streams를 읽어 조원·운영자에게만 보냄 |
| 푸시 워커 | `services/worker_push.py` | 조 제안·확정을 Expo 푸시로 (소비자 그룹) |
| 혼잡 예측 워커 | `services/worker_predict.py` | 현재 대기 인원을 그대로 씀 (모델 자리만) |
| 동승 매칭 워커 | `services/worker_match.py`, `matching.py` | 방향 8분할 + 3~4명 자르기 (OR-Tools 자리) |
| 배정·확정 관리 | `api.py`의 confirm | 별도 서버 없이 api 안에 |
| ElastiCache Redis | `redis` | 같은 키 구조 |
| RDS PostgreSQL + PostGIS | `postgres` + `services/migrations/` (Alembic) | `users`, `trips`, `trip_members`, `ride_requests`. 구조 변경은 `alembic revision -m "..."` |
| OSRM | `osrm` (profile) | 지도 데이터 준비 후 |
| 가상 기사·승객 시뮬레이터 | `services/simulator.py` | 승객만 |
| 모델 재학습 (15분) | 없음 | 2단계 이후 |
| 승객·기사 앱 (React Native) | `apps/` | 비어 있음 |
| AWS (VPC·EKS·RDS…) | `infra/`, `k8s/` | Terraform 세 층과 앱 매니페스트. 실행 순서는 [infra/README.md](infra/README.md), 배포 담당에게는 [docs/cicd-handoff.md](docs/cicd-handoff.md) |

## 부하 테스트

```powershell
docker compose --profile load run --rm loadtest                                   # 10분 5만 명 (초당 83건)
$env:LOAD_TOTAL=10000; $env:LOAD_SECONDS=120; docker compose --profile load run --rm loadtest   # 2분 같은 속도
```

제안된 조는 바로 확정한다고 가정한다. 매칭 워커 로그의 `tick`이 매칭 한 번 걸린 시간.
EKS에서 크게(동시 접속 20만까지) 치는 방법은 [loadtest/README.md](loadtest/README.md).

| 2026-12-21, 노트북 Docker 1대 | 신청 응답 p50 / p95 / p99 | 매칭 tick | 신청→조 제안 p95 |
|---|---|---|---|
| 처음 (10분 5만 명) | 2.1s / 17.3s / 27.8s | 최대 3.4s | 32s |
| 처음 (같은 속도 2분 시점) | — / 8.2s / — | — | 28s |
| 수정 후 (2분 1만 명) | 0.003s / 1.3s / 3.3s | 최대 0.65s | 27.7s |

수정: api가 확정마다 Postgres 연결을 새로 열던 것 → 연결 풀. 매칭 워커가 사람마다 Redis를 따로 부르던 것 → pipeline.
남은 튐: 30초마다 조 600여 개가 한꺼번에 확정 요청을 보내는 순간. 실제로는 사람들이 몇 초에 걸쳐 누르므로 이보다 덜 몰린다.

## OSRM (선택)

1. Geofabrik에서 `south-korea-latest.osm.pbf`를 받는다.
2. 서울만 잘라 `osrm/seoul.osm.pbf`로 둔다. 예: `osmium extract -b 126.76,37.42,127.19,37.70 south-korea-latest.osm.pbf -o osrm/seoul.osm.pbf`
3. `docker compose --profile osrm run --rm osrm-prep`로 한 번 전처리한다 (수 분).
4. `docker compose --profile osrm up -d osrm`. 확인: http://localhost:5000/route/v1/driving/127.0736,37.5148;127.0276,37.4979

## 다음에 할 것 (이번 초안에서 뺀 것)

- 매칭: OR-Tools로 하차 순서·경로 비용까지 보고 조 편성
- 예측: 공공데이터(공연·날씨·택시 수요)로 학습한 모델을 S3에서 읽기
- 기사 쪽: 기사 위치 GEO, 배차 수락 흐름
- 로그인: 운영자가 기사를 승인하는 화면(지금은 DB에서 `users.role`을 직접 바꾼다), 백오피스(`web/`, React + Vite)를 api의 `/admin`으로 서빙
- 길찾기 `/api/route`: 엔진(OSRM·Valhalla) 정하면. 앱은 반드시 이 경로를 거친다
- 2단계: AWS 바닥층(EKS) — 코드는 `infra/`·`k8s/`·`loadtest/`, 실행 순서는 [infra/README.md](infra/README.md)
