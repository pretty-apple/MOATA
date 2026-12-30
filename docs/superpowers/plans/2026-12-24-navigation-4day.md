# 자체 길찾기 엔진 내비게이션 4일 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** OSM 데이터로 길찾기 엔진을 직접 만들어 경로 계산, 배차 ETA, 회전 안내, 재탐색에 모두 연결한다. **4일차 완료 기준은 OSRM 서버를 꺼도 내비게이션이 처음부터 끝까지 동작하는 것이다.**

**Architecture:** 서버가 서울 전체 도로망을 메모리에 올리고 직접 만든 엔진으로 모든 경로를 계산한다. OSRM은 `services/tools/nav_check.py`에서 결과를 비교할 때만 부르고, `services/navigation/`은 OSRM을 전혀 모른다. 화면은 Expo 기사 앱에 피그마 D07·D10대로 만들고 지도는 네이버를 쓴다. 안내 로직은 화면과 분리한 TypeScript 파일에 둔다.

**Tech Stack:** FastAPI, Python 표준 라이브러리(엔진), Expo 58 기사 앱(`apps/driver`), 네이버 지도(`@mj-studio/react-native-naver-map`), `expo-speech`, OSRM v5.27.1(비교 도구 전용)

**Spec:** 별도 설계 문서 없음. 기준은 [경로 탐색 사전 기술 조사](https://app.notion.com/p/43fcdce60fc780d2b7cef0cd9bf47930), [API 명세서](https://app.notion.com/p/65fcdce60fc7832891ba01a86191c3b6), B와 주고받은 함수 형식(아래에 옮김).

## 4일 요약

| 날 | 만드는 것 | 완료 기준 |
|---|---|---|
| 1일차 | 도로망, 일방통행, 다익스트라 | 우리 엔진으로 잠실 → 강남역 경로가 나온다 |
| 2일차 | 회전 금지, A*, B용 함수 2개, OSRM과 1차 비교, 앱에 네이버 지도 띄우기 | B의 예시 입력에 답하고, 아이폰과 안드로이드에서 빈 지도가 뜬다 |
| 3일차 | 회전 안내, D07·D10 화면, 모의 주행, 음성, 실제 GPS(앱을 켜 둔 상태) | OSRM 없이 승차장부터 석촌역까지 회전 안내와 모의 주행이 끊기지 않는다 |
| 4일차 | 재탐색, 2차 비교, OSRM을 끈 전체 확인 | OSRM 없이 시연이 끝까지 돌아간다 |

**늦어지면 미루는 순서:** 실물 휴대폰 확인 → 음성(글자만 표시) → 실제 GPS(4일차 재탐색 뒤로) → 비교 200건(50건으로). 회전 금지, 재탐색, OSRM을 끈 확인은 빼지 않는다.

**2일차 끝 점검:** B용 함수가 아직 안 되면 지역을 잠실~강남역으로 줄이고 3일차로 넘어간다. OSRM으로 대신하지 않는다.

### 이번 4일에 하지 않는 것

- 지원 지역 밖 경로: `NO_ROUTE`로 답한다. 지역은 파일만 바꿔 넓힌다.
- 백그라운드 위치, 탑승·하차·종료 API와 DB, 실시간 교통·통제 도로, AWS 배포(도로 파일이 없으므로 `ERROR`로 답한다)
- 실제 도로 주행 안내: 동승 테스트 전에는 운전에 쓰지 않는다.

### 시작 전에 확인할 것

- [ ] GitHub 이슈를 만들고 `dev`에서 `feature/{이슈번호}-navigation` 브랜치 만들기
- [ ] Docker Desktop 켜기
- [ ] B에게 알리기: 거리 필드 `distance_meters`, 상태 `ERROR`, 4일 버전의 지원 지역

## Global Constraints

- `services/navigation/`에서 OSRM이나 다른 길찾기 서비스를 부르지 않는다.
- 지원 지역: 서울 전체. 경도 126.76~127.19, 위도 37.42~37.70. B의 예시 좌표가 모두 들어간다. (2026-12-24 결정)
- 좌표는 `lat`, `lng`. 거리는 미터 정수, 시간은 초 정수. 시각은 UTC이고 끝에 `Z`.
- 상태는 `OK`, `NO_ROUTE`, `TIMEOUT`, `ERROR`. `OK`가 아니면 거리·시간·ETA는 `null`.
- 경유지 순서는 바꾸지 않는다. ETA 결과는 입력 순서대로 주고, 일부 기사만 실패해도 나머지를 돌려준다.
- 계산 제한 시간은 3초. 목표는 경로 1건 1초, 기사 30명 ETA 3초 이내.
- 정확도가 50m보다 나쁜 GPS는 버린다. 40m 넘게 벗어난 상태가 5초 이어지면 재탐색한다.
- UI는 [피그마 3역할 목업](https://www.figma.com/design/JxoRMqp8wzbUNtJntIgtqM/pretty-apply?node-id=577-2228&m=dev)을 기준으로 한다. 내비는 D07(`577:4843`), 하차는 D10(`577:5057`), 종료는 D11(`577:5136`). 피그마에 없는 화면은 임의로 만들지 않고 사용자에게 묻는다.
- 화면에 `© OpenStreetMap contributors`와 "실제 표지판과 신호 우선"을 표시한다.
- 새 Python 패키지를 추가하지 않는다. 키와 토큰을 커밋하지 않는다(저장소 공개).
- 시연용 주소는 `NAV_DEMO=1`일 때만 열고 기사 로그인도 검사한다. 배포 환경에서 켜지 않는다.
- 아이폰과 안드로이드에서 모두 동작해야 한다. 공통 부품(`apps/packages/shared`)은 있는 것을 쓰고, 고칠 때는 먼저 묻는다.
- 네이버 키는 `.env`에만 두고 커밋하지 않는다. 앱에 들어가는 값이므로 콘솔에서 앱 ID `com.moata.driver`로만 쓸 수 있게 제한한다.
- 커밋 형식은 `feat(#이슈번호): ...`. PR은 하루에 하나, `dev`로 보낸다.
- 서버 테스트: `docker compose run --rm --build --no-deps api pytest -q tests/<파일>`

## Review Focus

1. 도착지가 같은 일방통행 도로의 뒤쪽이다 → 역주행하지 않고 돌아간다. (Task 1)
2. 좌표가 끊긴 주차장 길 옆이다 → 나갈 수 없는 길에 붙지 않고 이어진 도로에 붙는다. (Task 1)
3. 지원 지역 밖 좌표(부산 등) → 경계 도로에 붙이지 않고 `NO_ROUTE`다. (Task 3)
4. 경로가 같은 길을 다시 지난다 → 현재 위치가 뒤쪽 구간으로 건너뛰지 않는다. (Task 5C)
5. GPS가 한 번만 튄다 → 재탐색하지 않는다. (Task 6)

## 파일 구조

| 파일 | 역할 |
|---|---|
| `services/navigation/graph.py` | OSM 파일 → 도로망 |
| `services/navigation/engine.py` | 길찾기, 여러 기사 ETA |
| `services/navigation/guidance.py` | 경로 → 회전 안내 |
| `services/navigation/schemas.py`, `service.py` | B와 맞춘 형식, `calculate_route`, `estimate_pickup_etas` |
| `services/navigation/demo.py` | 시연용 주소와 목 운행 데이터 |
| `apps/driver/src/features/navigation/guide.ts`, `guide.test.ts` | 위치 맞추기, 안내 문구, 이탈 판단과 테스트 |
| `apps/driver/src/features/navigation/map.tsx` | 네이버 지도, 경로선, 차량 |
| `apps/driver/src/app/trip/[id].tsx` | D07·D10 화면 |
| `services/tools/nav_check.py` | OSRM과 비교. OSRM을 부르는 유일한 파일 |
| `services/tests/test_nav_engine.py`, `test_navigation.py` | 서버 테스트 |
| 수정: `docker-compose.yml`, `services/api.py`, `README.md`, `apps/driver/`의 `package.json`·앱 설정 | 설정 연결, 실행 방법 |

---

## 1일차

### Task 1: 도로망과 다익스트라

**Files:** Create `graph.py`, `engine.py`, `test_nav_engine.py`. Modify `docker-compose.yml`, `README.md`.

**Interfaces — Produces:**

```python
LatLng = tuple[float, float]
@dataclass(frozen=True)
class Edge: id: int; way_id: int; name: str; start: int; end: int; points: tuple[LatLng, ...]; meters: float; seconds: float; service_area: int | None
@dataclass
class Graph: edges: list[Edge]; next_edges: list[list[int]]; prev_edges: list[list[int]]; main: set[int]; leads_in: set[int]; leads_out: set[int]; cells: dict; turn_states: list[int]; turns: dict[int, list[int]]; uturns: set[tuple[int, int]]  # main: 서로 오갈 수 있는 가장 큰 도로 묶음. leads_in·leads_out: main으로 들어가기만·나가기만 하는 일방통행. cells: 가까운 도로를 찾는 격자. turn_states·turns·uturns: 교차로 유턴을 알아보는 상태와 벌점 줄 이동
@dataclass(frozen=True)
class Path: meters: float; seconds: float; points: list[LatLng]; edge_ids: list[int]
def load_graph(path: str) -> Graph
def find_path(graph, origin: LatLng, destination: LatLng, heading: int | None = None, deadline: float | None = None) -> Path | None  # use_astar는 2일차에 추가
```

탐색 단위는 "교차로 → 교차로"가 아니라 "도로 → 다음 도로"다. 2일차에 회전 금지를 넣을 때 `next_edges`만 줄이면 된다.

- [ ] **Step 1: 지도 준비.** 저장소 루트에서 실행한다. 원본은 약 295MB다.

```bash
curl -L -o osrm/south-korea.osm.pbf https://download.geofabrik.de/asia/south-korea-latest.osm.pbf
docker run --rm -v "$PWD/osrm:/data" debian:stable-slim sh -c "apt-get update -q && apt-get install -yq osmium-tool && \
  osmium extract -O -b 126.76,37.42,127.19,37.70 /data/south-korea.osm.pbf -o /tmp/seoul.osm.pbf && \
  osmium tags-filter -O /tmp/seoul.osm.pbf w/highway r/type=restriction -o /data/roads.osm"
```

- [ ] **Step 2: 설정.** `api`에만 `NAV_GRAPH_FILE: /map/roads.osm`과 `volumes: ["./osrm:/map:ro"]`. `NAV_DEMO: ${NAV_DEMO:-}`는 3일차에 `api`에 넣는다. README에 Step 1을 적는다.
- [ ] **Step 3: 실패하는 테스트.** 작은 OSM XML을 테스트 안에 문자열로 둔다.
  - `test_shortest_path`: 빠른 길의 `edge_ids`가 나온다.
  - `test_oneway`: `oneway=yes`를 거꾸로 가지 않고, `oneway=-1`은 반대로만 간다.
  - `test_same_oneway_road_behind`: 도착지가 뒤에 있으면 돌아간다.
  - `test_snaps_to_connected_road`: 더 가까운 끊긴 길 대신 `main` 도로에 붙는다.
  - `test_heading`: 양방향 도로에서 `heading`과 반대인 방향으로 출발하지 않는다.
  - `test_too_far_returns_none`: 가장 가까운 도로가 300m보다 멀면 `None`이다.
- [ ] **Step 4: 실패 확인 후 구현.** 읽기는 `xml.etree.ElementTree.iterparse`, 탐색은 `heapq`.
  - `highway`: `motorway`~`tertiary`와 `_link`, `unclassified`, `residential`, `living_street`, `service`. `access`·`motor_vehicle`이 `no`·`private`이면 뺀다.
  - 도로는 여러 길이 만나는 점과 길의 양 끝에서만 나눈다. 중간 점은 `points`에 둔다.
  - 속도(km/h)는 숫자 `maxspeed`, 없으면 motorway 80, trunk 60, primary·secondary 50, tertiary 40, residential·unclassified 30, 나머지 15. 실제 주행을 고려해 80%를 쓰고, `traffic_signals`마다 2초를 더한다.
  - `motorway`와 `junction=roundabout`은 `oneway=no`가 없으면 일방통행으로 본다. 바로 되돌아가기는 막다른 길에서만 허용한다.
  - 양쪽 차로가 나뉜 큰길(tertiary 이상)에서 60m 안에 150도 이상 돌아 반대 차로로 가면 교차로 유턴으로 보고 60초 벌점을 준다. 예상 시간에는 더하지 않는다. 지도에 따로 그려진 유턴 연결로(`_link`)와 한 도로가 그대로 굽은 곳은 벌점이 없다. (2026-12-24 결정)
  - 안쪽 길(`service`)은 목적지가 있는 단지만 들어간다. 경로가 없을 때만 단지에 들어갈 때마다 60초 벌점을 주고 다시 찾는다. 벌점은 예상 시간에 더하지 않는다.
  - `heading`을 알면 50m 안에서 방향 차이가 90도 이하인 도로에 붙인다. 그런 도로가 없으면 `heading`을 무시한다. (2026-12-25 결정)
  - 첫 도로와 마지막 도로는 지나는 비율만큼만 계산한다. `deadline`을 넘으면 `TimeoutError`를 낸다.
- [ ] **Step 5: 확인.** 실제 `roads.osm`에서 `(37.5154, 127.0731)` → `(37.4979, 127.0276)`의 경로와 걸린 시간을 출력한다.
- [ ] **Step 6: 커밋.** `feat(#이슈번호): OSM 도로망과 길찾기 엔진 추가`

---

## 2일차

### Task 1B: 실제 경로 10개 눈으로 보기

2일차 구현 전에 한다. 회전 금지는 아직 없으므로 금지된 좌회전은 기록만 하고 Task 2가 끝난 뒤 같은 10개를 다시 본다.

- [x] **Step 1: 그리기.** 시연 경로 3개(종합운동장 → 잠실새내역 → 잠실역 → 석촌역)를 포함한 10개를 지도에 그린다. 화면 파일은 확인용이며 커밋하지 않는다.
- [x] **Step 2: 확인.** 역주행, 끊긴 길, 주차장·아파트 단지 가로지르기, 이상하게 먼 우회를 찾아 사용자에게 보고한다.
- [x] **Step 3: 고치기.** 엔진 오류는 실패하는 테스트를 먼저 추가하고 고친다. OSM 데이터 오류는 기록만 한다.

### Task 2: 회전 금지, A*, 경유지 연결

**Files:** Modify `graph.py`, `engine.py`, `test_nav_engine.py`.

**사용자 결정 (2026-12-24):** 기사 ETA는 기사마다 `find_path`를 실행한다. 여러 도로에 걸친 회전 금지도 지금 넣는다. 110km/h를 넘는 `maxspeed`는 무시한다. A*를 넣는다. 경유지에서는 오던 방향으로 계속 간다. 시간대별 회전 금지는 항상 금지로 본다.

**Interfaces — Produces:** `find_path`가 앞 구간의 끝 상태를 받아 이어서 출발할 수 있고, `Path`가 자기 끝 상태를 준다. 끝 상태는 마지막 도로, 그 도로에서의 위치, 탐색 상태(유턴·회전 금지를 지나는 중인지)다. `Path.end`(`RoadEnd`)를 다음 `find_path`의 `origin`에 그대로 넣는다.

- [x] **Step 1: 실패하는 테스트.**
  - `test_no_left_turn`: 금지된 좌회전 대신 돌아간다. `test_only_straight_on`: 직진만 남는다.
  - `test_restriction_across_roads`: `via`가 도로인 `no_*`와 `only_*`를 지킨다. 같은 `via` 도로라도 다른 도로에서 들어온 차는 막지 않는다.
  - `test_restriction_does_not_open_uturn`: 회전 금지로 나갈 길이 없어져도 되돌아가기가 새로 생기지 않는다.
  - `test_conditional_restriction_always_applies`: `restriction:conditional`은 시간과 관계없이 금지다.
  - `test_bad_maxspeed`: `maxspeed=200`인 `residential`은 30km/h에 80%를 곱한 속도다.
  - `test_astar_matches_dijkstra`: 모든 도로 쌍에서 초가 같다. 도착 좌표가 도로에서 떨어진 경우, 유턴 벌점, 내부 도로 벌점을 포함한다.
  - `test_continues_from_waypoint`: 경유지 뒤에도 같은 도로를 같은 방향으로 이어 가고, 경유지를 끼고 금지된 회전이나 벌점 없는 유턴을 하지 않는다.
- [x] **Step 2: 실패 확인 후 구현.** 순서는 도로 연결 → 회전 금지 → `prev_edges`, 유턴 상태, `main`·`leads_in`·`leads_out`이다. `via`가 도로인 금지는 기존 `turn_states` 방식을 활용한다. `from`·`via`·`to` 중 하나라도 없는 관계(4,418개 중 539개, 이 중 `via` 없음 152개)는 적용할 수 없으므로 개수만 로그에 남긴다. 여러 도로에 걸친 `only_*`는 첫 도로부터 지정된 길을 벗어나지 못하게 한다. `only_u_turn`이 있는 곳(지도에 1곳)에서는 표지대로 되돌아가기만 허용한다. A* 예상 시간은 "도로에 맞춘 도착점까지의 직선거리 ÷ 도로망 최고 속도"다.
- [x] **Step 3: 확인 후 커밋.** Task 1B의 경로 10개를 다시 보고 전후 차이를 적는다. `feat(#이슈번호): 회전 금지와 A* 적용`

### Task 3: B용 함수

**Files:** Create `schemas.py`, `service.py`, `test_navigation.py`.

**Interfaces — Produces:**

```python
# RoutePoint: point_id, lat, lng, heading_degrees: int | None = None
# RouteIn:    depart_at, origin, waypoints: list[RoutePoint] = [], destination
# RouteOut:   status, distance_meters, duration_seconds, legs [{from, to, distance_meters, duration_seconds}], polyline [{lat, lng}], maneuvers = []
# PickupEtasIn:  depart_at, pickup {pickup_point_id, lat, lng}, candidates 1~30명 [{driver_id, vehicle_id, lat, lng, recorded_at, heading_degrees?}]
# PickupEtasOut: results [{driver_id, vehicle_id, pickup_point_id, status, distance_meters, duration_seconds, eta}]
async def calculate_route(req: RouteIn) -> RouteOut
async def estimate_pickup_etas(req: PickupEtasIn) -> PickupEtasOut
```

- [x] **Step 1: 실패하는 테스트.** 작은 도로망을 쓴다.
  - `test_waypoint_order_and_total`: `legs`가 입력 순서이고 합계가 `legs`의 합과 같다.
  - `test_failures`: 지역 밖 → `NO_ROUTE`, `TimeoutError` → `TIMEOUT`, 도로 파일 없음 → `ERROR`. 모두 거리가 `None`이다.
  - `test_eta`: 13:04:02Z 출발, 638초 → `"2026-12-24T13:14:40Z"`.
  - `test_one_driver_fails`: 상태가 `["OK", "NO_ROUTE"]`이고 순서가 유지된다.
  - `test_eta_matches_route`: 기사별 거리와 시간이 같은 좌표·방향의 `calculate_route`와 같다.
  - `test_eta_time_limit`: 제한 시간이 끝나면 먼저 계산한 가까운 기사는 `OK`, 남은 기사는 `TIMEOUT`이고 결과는 입력 순서다.
- [x] **Step 2: 실패 확인 후 구현.** 도로망은 `api` 서버가 켜질 때 한 번만 읽는다(약 11초). 도로 파일이 없어도 서버는 켜지고 길찾기만 `ERROR`다. 계산은 `asyncio.to_thread`로 돌려 다른 요청을 막지 않는다. 경유지에서는 앞 구간의 끝 상태를 넘겨 이어 간다. ETA는 승차장과 직선거리가 가까운 기사부터 계산하고 30명이 3초를 함께 쓴다.
- [x] **Step 2B: 성능 확인.** 실제 `roads.osm`과 `api` 컨테이너에서 승차장 5km·10km 안의 기사 30명을 고정 seed로 뽑아 각각 3번 잰다. 첫 도로망 읽기 시간은 따로 적는다. 목표는 3초 이내이며 이 Mac에서 컨테이너 없이 잰 값은 10km에 약 2~2.6초(다익스트라)였다. **결과(2026-12-25):** 5km 0.7~0.9초, 10km 2.1~3.0초(6번 중 1번, 1명 `TIMEOUT`). 엔진은 그대로 두고 B가 5km 안의 가까운 기사부터 보내도록 합의한다. 넘으면 임의로 바꾸지 말고 사용자에게 보고한다. 다음 후보는 후보 반경·인원 줄이기(B와 합의), 승차장에서 거꾸로 한 번 계산하기 순서다.
- [x] **Step 3: 통과 확인 후 커밋.** `feat(#이슈번호): 경로와 기사 도착 시간 함수 추가`. B에게 위치와 형식을 알린다.

### Task 4: OSRM과 1차 비교

**Files:** Create `services/tools/nav_check.py`. **Interfaces — Consumes:** `load_graph`, `find_path`.

- [x] **Step 1: 비교용 OSRM 준비.** README의 "OSRM" 순서로 `osrm/seoul.osm.pbf`를 만든다. `docker compose --profile osrm run --rm osrm-prep` 후 `docker compose --profile osrm up -d osrm`. macOS에서 5000번이 AirPlay와 충돌하면 시스템 설정에서 AirPlay 수신 모드를 끈다.
- [x] **Step 2: 도구 작성.** 지역 안에서 고정 seed로 N쌍을 뽑아 성공 수, 우리만 실패한 수, 거리 비율(우리 ÷ OSRM)의 중앙값, 우리 엔진의 평균·최대 계산 시간, 비율이 0.77~1.3을 벗어난 상위 10건의 좌표를 출력한다.
- [x] **Step 3: 실행.** `docker compose run --rm --build -e OSRM_HOST=http://osrm:5000 api python -m tools.nav_check 50` → 차이가 큰 경로를 지도와 로드뷰로 보고, 우리 쪽 오류면 테스트를 추가한 뒤 고친다. **결과(2026-12-25, 200쌍):** 거리 비율 중앙값 1.00, 크게 다른 3쌍은 유턴 벌점·비슷한 시간의 다른 길·출발 도로 차이였다. 로드뷰로는 보지 않았다.
- [x] **Step 4: 시간 확인.** 같은 경로의 예상 시간도 OSRM과 비교한다. OSRM에도 실시간 교통이 없으므로 참고값이다. OSM에는 빠진 신호등이 많아 보인다(서울역 → 종합운동장 약 15km에서 1개). 신호등 중복 제거보다 속도 비율 80%를 먼저 검토하고, 바꿀 값은 사용자가 고른다. **결정(2026-12-25):** 시간 비율 중앙값은 1.18이지만 OSRM에도 교통 정보가 없어 80%를 유지한다.
- [x] **Step 5: 커밋.** `feat(#이슈번호): 길찾기 엔진 비교 도구 추가`

### Task 4B: 앱에 네이버 지도 띄우기

1일차부터 엔진과 나란히 진행하고 **2일차 안에 끝낸다.** 안 되면 3일차에 지도를 그릴 수 없으므로 바로 보고한다.

**Files:** Modify `apps/driver/package.json`, 앱 설정(`app.json` 또는 `app.config.ts`), `apps/package-lock.json`. Create `apps/driver/src/features/navigation/map.tsx`.

- [x] **Step 1: 도구 준비.** iOS 26.4.1 시뮬레이터, CocoaPods 1.17.0, JDK 17, Android 에뮬레이터가 있다. 기본 Java는 21이므로 Android 빌드 때만 `JAVA_HOME=$(/usr/libexec/java_home -v 17)`을 쓴다. 두 플랫폼 모두 아직 빌드해 보지 않았다.
- [ ] **Step 2: 키.** 루트 `.env`에 들어 있다(2026-12-24 확인). Expo는 루트 `.env`를 읽지 않으므로 `NAVER_MAPS_CLIENT_ID`만 git에서 제외되는 `apps/driver/.env.local`로 옮긴다. Secret은 앱에 넣지 않는다. 콘솔에서 `Dynamic Map`과 앱 ID `com.moata.driver`(iOS·Android)를 확인한다.
- [ ] **Step 3: 라이브러리.** `apps/driver`에서 `npx expo install @mj-studio/react-native-naver-map expo-speech`. 설정은 라이브러리 공식 문서를 보고 따른다. 라이브러리 2.11.1은 React Native 0.85.1로 개발됐고 우리 앱은 0.88.2다. 맞는지는 아직 확인하지 않았으므로 빌드로 확인한다.
- [ ] **Step 4: 확인.** `npm run ios`, `npm run android`에서 잠실이 가운데인 지도가 보인다. `apps`에서 `npm run typecheck`가 통과한다.
- [ ] **Step 5: 커밋.** `feat(#이슈번호): 기사 앱에 네이버 지도 추가`

---

## 3일차

**핵심 완료 기준:** OSRM 없이 자체 엔진으로 승차장부터 석촌역까지 회전 안내와 모의 주행이 끊기지 않는다. 음성과 실제 GPS는 그다음에 붙인다.

**순서:** 5A 회전 제한 수정 → 5B 서버 회전 안내와 API → 5C 위치 처리 → 5D 지도와 D07·D10 → 5E 음성 → 5F 실제 GPS. 하나가 끝날 때마다 사용자에게 보고한다.

**사용자 결정 (2026-12-25):**

- D1: 비스듬히 갈라지는 길도 `fork`로 안내한다.
- D2: 승차장 시연 좌표는 B의 예시와 같은 `37.5154,127.0731`을 그대로 쓴다. 경로는 약 124m 떨어진 도로에서 끝난다. 승차장 표시는 원래 좌표에 두고, 경로선을 그곳까지 억지로 잇지 않는다.
- D3: 승차장에서도 오던 방향으로 출발한다. 약 130m 앞 막다른 곳의 유턴은 정상이고 `uturn`으로 안내한다.
- D4: D07에서 아직 기능이 없는 버튼은 피그마 모양대로 두고 누를 수 없게 한다. 화면 읽기 기능에도 비활성으로 알린다.
- D5: 실제 GPS는 시뮬레이터에 움직이는 위치를 넣어 확인한다. 실물 휴대폰은 그다음에 한다.

### Task 5A: 여러 도로에 걸친 `only_*` 수정

2일차 브랜치(`feature/27-navigation-day2`)에서 고쳐 2일차 PR에 넣는다. 합쳐진 뒤 `dev`에서 3일차 브랜치를 만든다.

**오류 (2026-12-25 재현):** `from` 1 → `via` 2 → `to` 3이 `only_straight_on`인데, `via` 도로 중간의 샛길 4로 빠지는 `1 → 2 → 4`가 허용된다. `_apply_restrictions`가 `to`로 이어지는 마지막 점에서만 다른 길을 막기 때문이다.

**Files:** Modify `services/navigation/graph.py`, `services/tests/test_nav_engine.py`.

- [x] **Step 1: 실패하는 테스트.** `test_only_restriction_blocks_leaving_via_early`: 위 도로망에서 1에서 들어온 차는 4로 바로 빠지지 못한다. 4에서 2로 들어온 차와 2에서 출발한 차는 막지 않는다. `via` 도로가 두 개일 때도 같다.
- [x] **Step 2: 구현.** `from`으로 들어와 `via`를 지나는 중이면 `to`까지 이어지는 도로만 남긴다. `to`까지 이어지는 길이 없으면 아무것도 막지 않는다.
- [x] **Step 3: 확인 후 커밋.** 기존 길찾기 테스트가 모두 통과하고, 경로 10개의 전후 차이를 적는다. **결과(2026-12-25):** 경로 10개는 바뀌지 않았다. `fix(#27): 여러 도로에 걸친 직진 전용 제한 수정`

### Task 5B: 회전 안내와 시연 API

**Files:** Create `services/navigation/guidance.py`, `services/navigation/demo.py`. Modify `service.py`, `schemas.py`, `services/api.py`, `docker-compose.yml`(`api`에 `NAV_DEMO: ${NAV_DEMO:-}`), `services/tests/test_navigation.py`.

**Interfaces — Produces:**

```python
# Maneuver: type "turn" | "fork" | "arrive", modifier "left" | "right" | "uturn" | None,
#           name: str, lat, lng, along_meters: int, point_id: str | None (arrive만)
def make_maneuvers(graph: Graph, path: Path) -> list[Maneuver]
# RouteOut.maneuvers: along_meters는 전체 경로의 출발점부터 잰다. 구간마다 마지막은 arrive다
# GET  /api/v1/driver/nav-demo/trip
# POST /api/v1/driver/nav-demo/route   RouteIn → RouteOut
```

- [ ] **Step 1: 실패하는 테스트.**
  - `test_turns`: 90도 우회전 → `right`, 좌회전 → `left`.
  - `test_bend_is_not_a_turn`: 다른 도로가 만나지 않는 굽은 길은 안내가 없다.
  - `test_turn_where_other_exits_are_banned`: 일방통행이나 회전 금지 때문에 갈 수 있는 길이 하나뿐이어도, 도로가 실제로 만나는 곳에서 꺾으면 안내한다.
  - `test_fork`: 30도 미만으로 이름 있는 도로를 벗어나면 `fork`이고, 그 도로를 계속 가면 안내가 없다.
  - `test_uturn_across_roads_is_one`: 큰길 → 짧은 연결 도로 → 반대 방향 큰길은 좌회전 두 번이 아니라 `uturn` 하나다. 막다른 길에서 되돌아가기도 `uturn`이다.
  - `test_along_with_waypoints`: 경유지가 도로 중간에 있어도 `along_meters`가 polyline에서 잰 거리와 1m 이내로 같고, `arrive`가 구간마다 순서대로 나온다.
  - `test_demo_is_off_by_default`: `NAV_DEMO`가 `1`이 아니면 404다. `test_demo_needs_driver_token`: 토큰이 없거나 승객 토큰이면 401이다.
  - `test_mock_trip_shape`: 모든 `stops`에 `stop_id`, `sequence`, `lat`, `lng`, `passengers`가 있다.
- [ ] **Step 2: 회전 안내 구현.** 갈림길인지는 `next_edges`의 개수가 아니라 그 점에서 실제로 만나는 도로로 판단한다. 각도는 교차점 앞뒤 20m로 잰다. 30도 이상이면 회전, 150도 이상이면 유턴이다. 60m 안에서 같은 쪽으로 연달아 꺾은 합이 150도 이상이면 유턴 하나로 합친다. 30도 미만이어도 가던 이름의 도로가 계속되는데 그 도로를 벗어날 때 `fork`를 낸다.
- [ ] **Step 3: 시연 API 구현.** 응답 형식과 `Driver` 인증은 기존 라우터를 따른다. 목 데이터는 피그마를 따른다: B구역 3번 칸 `37.5154,127.0731`, 잠실새내역(민지) `37.5113,127.0863` → 잠실역(윤서) `37.5122,127.1007` → 석촌역(지호) `37.5054,127.1069`. 기사 출발점은 삼성역 근처 `37.5088,127.0631`(지금 승차장 좌표까지 약 2.8km). `ASSIGNED`, `state_version` 12. 경로는 승차장과 하차지 전체를 한 번에 계산한다.
- [ ] **Step 4: 실제 도로 확인.** 시연 경로의 안내를 표로 출력해 사용자에게 보인다. 올림픽로 → 백제고분로(22m) → 올림픽로와 승차장 앞 막다른 곳은 각각 유턴 하나로 나와야 한다.
- [ ] **Step 5: 커밋.** `feat(#이슈번호): 회전 안내와 내비 시연 API 추가`

### Task 5C: 위치 처리 (화면 없이)

모의 주행과 실제 GPS가 같은 함수를 쓰게 한다. 테스트는 기존처럼 `node --test`로 돌린다.

**Files:** Create `apps/driver/src/features/navigation/guide.ts`, `guide.test.ts`.

**Interfaces — Produces:**

```ts
type Position = { lat: number; lng: number; accuracy: number; heading: number | null; time: number };
type Progress = { along: number; lat: number; lng: number; offMeters: number };
snapToRoute(route, position, prevAlong, legIndex) // → Progress
nextManeuver(maneuvers, along)                    // → { maneuver, metersLeft } | null
instructionText(maneuver, metersLeft)             // → string
startGuide(route)                                 // → { along: 0, legIndex: 0, announced: 비어 있음 }. 경로가 바뀌면 다시 부른다
moveGuide(guide, route, position)                 // → { guide, announce: string | null }. 정확도 50m 초과는 그대로 돌려준다
```

- [ ] **Step 1: 실패하는 테스트.**
  - 10m 옆의 점은 `offMeters`가 9~11이다. 정확도 51m인 위치는 진행 거리를 바꾸지 않고 50m는 바꾼다.
  - 왕복 도로(갔던 길을 되돌아오는 경로)를 끝까지 따라가면 `along`이 계속 늘고 한 번에 30m 넘게 건너뛰지 않는다. 막다른 곳에서 유턴할 때도 같다.
  - 유턴 뒤 20m 떨어진 반대 차로를 지날 때, 진행 방향이 반대인 차로에 붙지 않는다.
  - 교차로에서 옆으로 25m 한 번 튀어도 다른 구간으로 넘어가지 않고 다음 위치에서 이어진다.
  - 다음 하차지 구간의 도로가 더 가까워도 하차 확인 전에는 넘어가지 않는다.
  - `right`, 300 → `"300m 앞에서 우회전하세요"`. `fork`·`right`, 300 → `"300m 앞에서 오른쪽 길로 가세요"`. `arrive` → `"목적지에 도착했습니다"`.
  - 320 → 290 → 310 → 250 → 90m에서 안내는 290과 90에서 한 번씩만 나온다. 시작이 90m면 100m 안내만 한 번 나온다.
  - `startGuide`를 다시 부르면 진행 거리와 안내 기록이 비고, 새 경로에서 같은 거리의 안내가 다시 나온다.
- [ ] **Step 2: 구현.** 지금 구간 안의 `prevAlong - 30m`~`+300m`에서만 찾는다. 방향 값이 있으면 90도 넘게 다른 선은 뺀다. 거리 차이가 5m 이내인 후보는 `prevAlong`에 가까운 쪽, 같으면 앞쪽을 고른다. 40m 안에 없으면 진행 거리를 유지하고 `offMeters`만 알려 4일차 이탈 판단에 넘긴다. 전체 경로에서 다시 찾지 않는다.
- [ ] **Step 3: 커밋.** `feat(#이슈번호): 경로 위 위치와 안내 계산 추가`

### Task 5D: 지도와 D07·D10 화면

**Files:** Create `apps/driver/src/app/trip/[id].tsx`. Modify `map.tsx`, `map.web.tsx`, `apps/driver/src/app/_layout.tsx`(로그인해야 열리는 쪽), `apps/driver/src/app/index.tsx`(개발용 진입 버튼).

- [ ] **Step 1: 빌드 준비.** 프로젝트 폴더 이름이 바뀌었으므로 기존 네이티브 빌드가 깨지면 `npx expo prebuild --clean`부터 한다. `npx expo install expo-location expo-speech`를 지금 함께 넣고 위치 권한 문구도 적어 앱을 한 번만 다시 빌드한다. `expo-location`은 승객 앱과 같은 버전을 쓴다.
- [ ] **Step 2: 지도.** `NavigationMap`이 경로선, 차량(위치와 방향), 승차장·하차지 이름을 받는다. 안내 중에는 지도가 차량을 따라간다. 웹 실행은 깨지지 않아야 한다.
- [ ] **Step 3: 화면.** 구현 전에 피그마 D07(`577:4843`), D10(`577:5057`), D11(`577:5136`)을 읽는다. 상태는 `승차장 이동 → 하차 1 → 하차 2 → 하차 3 → 종료` 한 방향으로만 간다.
  - `길 안내 시작`: D07의 지도를 크게 펼치고 위에 회전 안내와 남은 거리를 표시한다.
  - `승차장 도착` → D10. `{이름} 하차 확인`마다 다음 구간으로 넘어간다. 두 번 눌러도 한 명만 내린다. 석촌역 하차 뒤 `운행 종료`. 서버에 저장하지 않는다.
  - 경로를 못 받으면 "경로를 찾지 못했어요"와 `다시 시도`를 보인다.
- [ ] **Step 4: 모의 주행.** 개발용 빌드에서만 보인다. 1초마다 시속 40km로 경로 위 위치를 만들어 `moveGuide`에 넘기고, 확인용으로 5배속을 둔다. 구간 끝에서 멈추고 버튼을 기다린다. 차량 위치를 바꾸는 곳은 한 군데이고, 위치 출처는 `모의 주행`과 `GPS` 중 하나만 켜진다. 바꿀 때 이전 출처를 먼저 끈다.
- [ ] **Step 5: 확인 후 커밋.** OSRM을 끈 상태로 한 플랫폼에서 석촌역까지 진행하고, 다른 플랫폼에서도 화면과 경로선이 뜨는지 본다. **여기까지가 3일차 핵심 완료다.** `feat(#이슈번호): 기사 앱 길 안내 화면 추가`

### Task 5E: 음성 안내

- [ ] **Step 1: 연결.** `moveGuide`가 준 `announce`만 `expo-speech`(`ko-KR`)로 읽는다. 새 안내가 나오면 이전 음성을 멈춘다. 화면을 나가거나 앱이 뒤로 가거나 운행이 끝나면 멈춘다.
- [ ] **Step 2: 확인 후 커밋.** 시연 경로에서 같은 안내가 두 번 나오지 않고, 화면을 나가면 바로 멈춘다. `feat(#이슈번호): 길 안내 음성 추가`

### Task 5F: 실제 GPS 연결

앱을 켜 둔 상태만 다룬다. 서버로 위치를 보내는 것은 B 담당이라 넣지 않는다.

- [ ] **Step 1: 연결.** 길 안내를 시작할 때 권한을 묻고, 받은 위치를 `moveGuide`에 넘긴다. 정확도를 모르면 버린다. 멈춰 있거나 방향을 모르면 `heading`은 `null`이다. 화면을 나가거나 앱이 뒤로 가면 위치 받기를 멈추고, 돌아오면 다시 시작한다. 권한 창이 떠 있는 동안 화면을 나가도 위치 받기가 남지 않는다.
- [ ] **Step 2: 권한 거부.** 피그마에서 해당 화면을 찾지 못했다. 승객 앱과 같은 문구("휴대폰 설정에서 위치 사용을 허용해 주세요.")를 쓰고 `다시 시도`를 둔다. 위치 기능이 꺼진 경우도 안내한다.
- [ ] **Step 3: 시뮬레이터 확인.** 개발용 모의 주행이 아니라 실제 GPS 경로를 시험한다. iOS는 `xcrun simctl location booted start --speed=11 <좌표들>`, Android는 `adb emu geo fix <경도> <위도>`.
- [ ] **Step 4: 실물 휴대폰.** 3일차 완료 기준에는 넣지 않는다. API는 `127.0.0.1:8000`에만 열려 있어 휴대폰에서 바로 접속할 수 없다.
  - Android: USB로 연결해 `adb reverse tcp:8000 tcp:8000`을 쓰고 `EXPO_PUBLIC_API_URL=http://localhost:8000`으로 켠다. 서버 설정은 바꾸지 않는다.
  - iPhone: 같은 Wi-Fi에서 Mac 주소로 접속해야 한다. 포트를 여는 방법은 사용자와 정하고, 시험이 끝나면 닫는다. 앱 서명과 `http` 접속이 막히는지도 확인해야 한다.
  - 걸으며 차량 표시와 남은 거리가 따라오는지 본다. 운전하면서 확인하지 않는다.
- [ ] **Step 5: 커밋.** `feat(#이슈번호): 길 안내에 실제 GPS 연결`

---

## 4일차

### Task 6: 이탈 감지와 재탐색

**Files:** Modify `guide.ts`, `guide.test.ts`, `trip/[id].tsx`. **Interfaces — Produces:** `createOffRouteDetector({ meters = 40, seconds = 5 })` → `(offMeters, accuracyMeters, timeMs) => boolean`

- [ ] **Step 1: 실패하는 테스트.** 60m가 1초만 이어지면 `false`, 0~5초 이어지면 5초에 `true`, 정확도 80m면 계속 `false`.
- [ ] **Step 2: 구현과 화면 연결.** 개발용 `경로 벗어나기`는 차를 60m 옆으로 옮긴다. 이탈하면 현재 위치와 방향으로, 아직 가지 않은 승차장·하차지만 넣어 경로를 한 번만 요청한다. 새 경로를 받으면 `startGuide`로 진행 거리, 다음 회전, 음성 기록을 비우고 말하던 음성을 멈춘다. 기다리는 동안 하차 확인을 눌렀다면 늦게 온 경로는 버린다. 실패하면 기존 경로를 지우지 않고 5초 뒤 다시 시도한다.
- [ ] **Step 3: 통과 확인 후 커밋.** `feat(#이슈번호): 경로 이탈과 재탐색 추가`

### Task 7: 2차 비교와 OSRM을 끈 전체 확인

- [ ] **Step 1: 2차 비교.** `nav_check`를 200쌍으로 실행하고 결과 숫자를 PR에 적는다.
- [ ] **Step 2: OSRM 끄기.** `docker compose --profile osrm stop osrm` 후 `docker compose ps`에 `osrm`이 없다. `grep -rni osrm services/navigation`은 결과가 없다.
- [ ] **Step 3: 완료 기준 확인.** OSRM이 꺼진 상태에서 `NAV_DEMO=1 docker compose up -d --force-recreate api`로 시연 설정을 켜고 API 컨테이너를 다시 만든 후 아이폰과 안드로이드에서 모두 확인한다.
  - [ ] 서버 테스트 전체, `apps`의 `npm run typecheck`와 `npm test` 통과
  - [ ] 기사 → B구역 3번 칸 → 잠실새내역 → 잠실역 → 석촌역 경로와 회전 안내
  - [ ] 이탈 후 재탐색
  - [ ] B의 예시 입력으로 `calculate_route`와 `estimate_pickup_etas`가 `OK`
  - [ ] 앱을 다시 켜지 않고 전체 시연 두 번
- [ ] **Step 4: README와 `apps/README.md`에 실행 방법을 적고 커밋.** `docs(#이슈번호): 내비 실행 방법 추가`

---

## 4일 이후

1. 이미 있는 `trips` 표(마이그레이션 0005)에 맞춰 도착·탑승·출발·하차·종료 API 만들기
2. 기사용 경로 API 추가(팀 합의 먼저)
3. 실시간 속도 반영. 경로는 계속 자체 엔진이 계산하고 외부에서는 도로별 속도만 가져온다
   1. 서울시 실시간 도로 소통 정보나 ITS 중 하나를 고른다. 제공 도로 범위, 갱신 주기, 호출 한도, 이용 조건을 먼저 확인한다
   2. API의 도로 번호를 OSM 도로와 위치·방향으로 짝짓고, 잠실~강남에서 맞게 짝지은 비율을 잰다. 가장 어려운 부분이다
   3. 속도를 주기적으로 받아 저장하고 경로와 배차 ETA에 똑같이 쓴다. 값이 없거나 오래됐으면 지금의 고정 비율을 쓴다
   4. 바뀐 속도에서도 A*가 가장 빠른 길을 찾는지, 막히는 시간의 예상 시간이 실제와 가까워졌는지 확인한다
   5. 쌓인 기록으로 요일·시간대별 속도를 만들어 먼 구간의 예상 시간에 쓴다
   6. 통제 도로를 뺀다
4. 지원 지역 넓히기. 메모리와 계산 시간을 다시 잰다
5. 백그라운드 위치 연결(위치 전송은 B 담당)
6. 일방통행·회전 금지 위반 0건과 동승 테스트를 통과한 뒤 실제 안내에 쓰기
