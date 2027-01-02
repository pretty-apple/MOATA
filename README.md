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
- 관리자 웹: http://localhost:8000/admin/ ([web/README.md](web/README.md))
- 실시간: ws://localhost:8001/ws

## `/api/v1` API를 만들 때

노션 API 명세서의 공통 규칙은 `services/core/`에 있다. 쓰는 법은 각 파일 맨 위에 적었다. 기능별 폴더를 만드는 법은 [docs/folder-structure.md](docs/folder-structure.md)에 있다.

| 필요한 것 | 쓰는 것 |
|---|---|
| 주소 | `APIRouter(prefix="/api/v1/customer/...")`. 접두사는 `include_router`가 아니라 여기에 적는다 (지표에 전체 주소가 남게) |
| 응답·오류 형식 | `core/http.py`의 `ok(...)`, `ApiError(409, "코드", "메시지")` |
| 로그인한 사용자 | `core/auth.py`의 `user: Customer`, `Driver`, `Admin` |
| 중복 요청 방지 (`Idempotency-Key`) | `core/idempotency.py`의 `once(...)` |
| 놓치면 안 되는 이벤트 | 저장하는 트랜잭션 안에서 `core/outbox.py`의 `add_event(...)`. `worker_outbox.py`가 Redis `events:v1`로 보낸다 |
| 앱별 WebSocket | `/api/v1/customer/stream`, `/api/v1/driver/stream`. 토큰 확인까지만 있고 이벤트 전달은 아직 없다 |
| 서류 파일 | AWS의 비공개 버킷(환경 변수 `DOCUMENTS_BUCKET`). `api`만 올리고 읽을 수 있다. 업로드 코드와 라이브러리(`boto3`, `python-multipart`)는 그 API를 만들 때 넣는다 |

`/api/requests`, `/api/groups/...`, `/ws`는 처음 만든 시험용이고 `TEST_ROUTES=1`일 때만 열린다(`docker-compose.yml`에서만 켠다). `/ws`는 로그인 없이 모든 이벤트를 모두에게 보내므로 실제 사용자 정보를 싣지 않는다.

## 한 바퀴 흐름

```
simulator ─POST /api/requests─▶ api ─▶ Redis 대기 풀(GEO)
                                       │ 30초마다
                              worker-match: 방향별 3~4명 조 편성
                                       │ SET hold:{id} NX EX 60  (임시 확보)
                                       ▼
                    Redis Pub/Sub "events" ─▶ realtime ─WebSocket─▶ simulator
simulator ─POST /api/groups/{id}/confirm─▶ api ─▶ Postgres confirmed_groups (확정)
```

확정이 60초 안에 안 오면 hold 키가 사라지고, 그 사람은 대기 풀에 남아 있어 다음 차례에 다시 묶인다.

## v3 상자 ↔ 여기

| v3 상자 | 여기 | 상태 |
|---|---|---|
| API 서버 (FastAPI) | `services/api.py`, `rides/` | 신청·확정만 |
| 실시간 서버 (WebSocket) | `services/realtime.py` | `/ws`는 모두에게 보냄, 앱별 stream은 토큰 확인까지만 |
| 이벤트 발행 워커 (Outbox) | `services/worker_outbox.py` | DB `outbox` 표 → Redis `events:v1`. `notices`의 `PUSH` 알림 → FCM(`notifications/sender.py`, 키가 있을 때만) |
| 혼잡 예측 워커 | `services/worker_predict.py`, `prediction/live.py` | 1분마다 DB의 호출로 5분·10분 뒤를 예측해 저장. 5분마다 서울시 도시데이터를 받는다 ([설명](docs/forecast.md#실시간-예측-db)) |
| 정산·결제 워커 | `services/worker_payments.py`, `fares/`, `payments/` | 로컬은 가짜 결제사, 키를 넣으면 포트원. [docs/payments.md](docs/payments.md) |
| 동승 매칭 워커 | `services/worker_match.py`, `matching/` | 방향 8분할 + 3~4명 자르기 (OR-Tools 자리) |
| 배정·확정 관리 | `rides/`의 confirm | 별도 서버 없이 api 안에 |
| ElastiCache Redis | `redis` | 같은 키 구조 |
| RDS PostgreSQL + PostGIS | `postgres` + `services/migrations/` (Alembic) | 임시 조 확정 `confirmed_groups`, 공통 표 `outbox`·`idempotency_keys`, ERD와 API 명세 기준 표 76개(`0003`~`0006`). 구조 변경은 `alembic revision -m "..."` |
| 길찾기 | `services/navigation/` | 자체 엔진. 기사 앱 연결은 시연용 주소까지만. OSRM은 비교용 `osrm` (profile) |
| 가상 기사·승객 시뮬레이터 | `services/tools/simulator.py` | 승객만 |
| 모델 재학습 (15분) | 없음 | 2단계 이후 |
| 승객·기사 앱 (React Native) | `apps/` | 가입·로그인, 승객 내 정보. 실행은 [apps/README.md](apps/README.md) |
| 관리자 웹 (React + Vite) | `web/` | 로그인, 권한 보기. api가 `/admin/`으로 보여 줌 |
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

## 길찾기 지도 (선택)

자체 길찾기(`services/navigation/`)가 읽는 서울 도로 파일이다. 없어도 다른 기능은 그대로 동작한다. 저장소 루트에서 실행한다(원본 약 295MB, 결과 `osrm/roads.osm` 약 175MB, 커밋되지 않음).

```bash
curl -L -o osrm/south-korea.osm.pbf https://download.geofabrik.de/asia/south-korea-latest.osm.pbf
docker run --rm -v "$PWD/osrm:/data" debian:stable-slim sh -c "apt-get update -q && apt-get install -yq osmium-tool && \
  osmium extract -O -b 126.76,37.42,127.19,37.70 /data/south-korea.osm.pbf -o /tmp/seoul.osm.pbf && \
  osmium tags-filter -O /tmp/seoul.osm.pbf w/highway r/type=restriction -o /data/roads.osm"
```

지도 데이터: © OpenStreetMap contributors

이어서 `api`가 바로 읽는 지도 파일 `osrm/roads.graph`(약 54MiB)로 바꾼다. `api`는 켜질 때 이 파일만 읽는다(1초 이내, 지도 메모리 약 66MiB).

```bash
docker compose run --rm --build --no-deps -v "$PWD/osrm:/out" api python -m tools.pack_graph /map/roads.osm /out/roads.graph
```

`roads.osm`을 새로 받았거나 `services/navigation/graph.py`, `roads.py`를 고쳤으면 다시 바꾸고 `api`를 다시 켠다.

```bash
NAV_DEMO=1 docker compose up -d --build --force-recreate api                    # 기사 앱의 길 안내 시연까지 켜기
docker compose run --rm --build api pytest -q tests/test_nav_engine.py tests/test_navigation.py tests/test_nav_check.py tests/test_roads.py
docker compose run --rm -e OSRM_HOST=http://osrm:5000 api python -m tools.nav_check 200   # OSRM과 비교. 아래 "OSRM"을 먼저 켠다
```

- `NAV_DEMO=1`일 때만 시연용 주소 `/api/v1/driver/nav-demo/trip`, `/route`, `/traffic`이 열린다. 기사 로그인이 필요하고, 배포 환경에서는 켜지 않는다.
- `PUT /api/v1/driver/nav-demo/traffic`에 `{"road_name": "올림픽로", "kmh": 5}`를 보내면 그 기사의 시연 경로와 실제 운행의 경로·빠른 길 확인에서만 그 도로가 막힌다. 도로 이름은 지도와 똑같이 적는다. 한 번에 한 도로이고, 다시 보내면 바뀐다. `DELETE`로 끄거나 30분 뒤 저절로 꺼진다. 다른 기사와 배차 도착 시간은 바뀌지 않는다.
- 길찾기는 OSRM 없이 동작한다. OSRM은 결과를 비교할 때만 쓴다. 비교가 끝나면 `docker compose --profile osrm stop osrm`으로 끈다.
- 기사 앱에서 보는 방법은 [apps/README.md](apps/README.md)의 "길 안내 시연"에 있다.

### 도보 지도

`navigation/walking.py`의 `find_walk_route(here, pickup)`가 승객 위치에서 승차 지점까지 걷는 경로와 시간을 계산한다. 지도는 저장소에 든 `services/navigation/walk_jamsil.json.gz`(약 330KB)이고 처음 쓸 때 한 번 읽는다. 범위는 잠실·올림픽공원 주변인 위도 37.49~37.54, 경도 127.04~127.15다.

`roads.osm`을 새로 받았거나 `services/tools/pack_walk.py`를 고쳤으면 저장소 루트에서 다시 만들어 커밋한다. 같은 `roads.osm`이면 같은 파일이 나온다.

```bash
docker compose run --rm --build --no-deps -v "$PWD/services/navigation:/app/navigation" api python -m tools.pack_walk /map/roads.osm
```

- 신호 대기 시간은 들어 있지 않다.
- 범위 밖은 계산하지 않고 `None`을 준다. 두 곳이 10m 이내일 때만 범위와 상관없이 답한다.
- 선분의 세 번째 값은 비트다. 1은 계단, 2는 큰 도로(`tertiary` 이상)를 건너는 횡단보도다. 길을 따라 처음 만나는 그런 횡단보도를 `crossing`으로 함께 준다. 지도에 횡단보도가 없는 곳에서 큰 도로를 건너는 경로도 있어, `crossing`이 없다고 건널 필요가 없는 것은 아니다.
- 계단을 피하는 경로는 없다. 계단은 절반 속도로 계산할 뿐이다.
- 출처: © OpenStreetMap contributors. `walk_jamsil.json.gz`는 OpenStreetMap 데이터로 만들었고 [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/)을 따른다.

### 실시간 교통 짝짓기 (선택)

ITS 교통 정보의 도로 번호(`linkId`)를 우리 도로와 잇는 `osrm/traffic_links.csv`, `osrm/traffic_links.json`을 만든다. ITS 국가교통정보센터(its.go.kr)에서 표준노드링크를 받아 `osrm/nodelink/`에 푼다. 아래 폴더 이름은 받은 날짜에 맞춘다. 원본은 읽기만 하고, 결과는 커밋되지 않는다.

```bash
docker run --rm -v "$PWD/osrm/nodelink/[2026-12-17]NODELINKDATA:/in:ro" -v "$PWD/osrm/nodelink:/out" \
  ghcr.io/osgeo/gdal:alpine-small-latest ogr2ogr -f GeoJSONSeq -oo ENCODING=CP949 -t_srs EPSG:4326 \
  -lco COORDINATE_PRECISION=7 -spat 126.755 37.415 127.195 37.705 -spat_srs EPSG:4326 \
  -select LINK_ID,F_NODE,T_NODE,ROAD_RANK,ROAD_NAME /out/seoul_links.geojsonl /in/MOCT_LINK.shp
docker compose run --rm --build --no-deps -v "$PWD/osrm:/out" api python -m tools.match_traffic /map/roads.osm \
  /map/nodelink/seoul_links.geojsonl "/map/nodelink/[2026-12-17]NODELINKDATA" 2026-12-17 /out/traffic_links
```

`roads.osm`을 새로 받으면 도로 번호가 바뀌므로 두 번째 명령을 다시 실행한다(약 35초). 이 도구는 ITS를 부르지 않는다.

`.env`에 `ITS_API_KEY`를 넣고 `NAV_TRAFFIC=1`로 켜면 `api`가 5분마다 ITS에서 속도를 받는다(서버 한 대당 하루 288번, 다시 켤 때마다 1번 더). ITS를 받지 못하면 `SEOUL_API_KEY`로 서울시 도시데이터에서 잠실 주변 속도만 받는다. 기본은 꺼짐이다. 꺼져 있거나 키·짝짓기 파일이 없으면 ITS를 부르지 않고 고정 속도로 길을 찾는다.

```bash
NAV_TRAFFIC=1 docker compose up -d --build --force-recreate api
```

## OSRM (선택)

1. Geofabrik에서 `south-korea-latest.osm.pbf`를 받는다.
2. 서울만 잘라 `osrm/seoul.osm.pbf`로 둔다. 예: `osmium extract -b 126.76,37.42,127.19,37.70 south-korea-latest.osm.pbf -o osrm/seoul.osm.pbf`
3. `docker compose --profile osrm run --rm osrm-prep`로 한 번 전처리한다 (수 분).
4. `docker compose --profile osrm up -d osrm`. 확인: http://localhost:5000/route/v1/driving/127.0736,37.5148;127.0276,37.4979

## 다음에 할 것 (이번 초안에서 뺀 것)

- 매칭: OR-Tools로 하차 순서·경로 비용까지 보고 조 편성
- 예측: 공공데이터(공연·날씨·택시 수요)로 학습한 모델을 S3에서 읽기
- 기사 쪽: 기사 위치 GEO, 배차 수락 흐름
- 계정·로그인 API는 있다(`services/accounts/`). 화면은 `apps/`와 `web/`에 있다. 로컬에서 인증번호는 `docker compose logs api`에 찍히고, 운영자 계정은 `docker compose exec api python tools/create_operator.py OP-14 이하늘 ADMIN`으로 만든다
- Redis Streams, iOS 푸시, 카카오 장소 검색, 길찾기 `/api/route`, 백오피스의 나머지 화면: 스택만 정했고 개발은 아직. 비밀값 자리는 `nmm/app`에 있다 ([infra/README.md](infra/README.md))
- 2단계: AWS 바닥층(EKS) — 코드는 `infra/`·`k8s/`·`loadtest/`, 실행 순서는 [infra/README.md](infra/README.md)
