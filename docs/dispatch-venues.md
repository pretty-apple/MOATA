# 배차 워커에 행사장과 승차 구역 추가하기

잠실학생체육관은 잠실종합운동장 단지 안에 있으므로 기존 `venue_jamsil`에
구역을 추가한다. 올림픽공원은 별도 행사장으로 등록한다.

## 등록 순서

1. 새 행사장이면 `event_venues`에 ID와 이름을 넣는다. 기존 행사장이면 이 단계는 건너뛴다.
2. `zones`에 행사장 ID, 구역 ID, 이름과 현장에서 확인한 승차 위치를 넣는다.
   좌표는 WGS84 기준이며 경도, 위도 순이다.
3. `bays`에 차가 설 수 있는 칸을 한 줄씩 넣는다. 같은 구역 안에서 칸 번호는 서로 달라야 한다.
4. `dispatch_pickup_policy`에 구역별로 승차 정책 한 건을 넣는다.
   승차 지점 ID는 전체에서 고유해야 한다. 정차 시간은 양의 정수, 마감 여유 시간은
   0 이상의 정수로 넣는다. 단위는 초다. 첫 버전은 1로 시작한다.

아래는 운영을 시작할 수 있는 구역과 칸을 등록하는 예시다. 꺾쇠 안의 값은
확인한 값으로 바꾼다. 구역과 칸의 ID도 다른 행사장과 겹치지 않게 정한다.

```sql
BEGIN;

INSERT INTO event_venues (event_venue_id, name)
VALUES ('venue_olympic_park', '올림픽공원');

INSERT INTO zones (zone_id, event_venue_id, name, location, status)
VALUES ('<구역 ID>', 'venue_olympic_park', '<구역 이름>',
        ST_SetSRID(ST_MakePoint(<경도>, <위도>), 4326)::geography, 'OPEN');

INSERT INTO bays (bay_id, zone_id, bay_no, status)
VALUES ('<칸 ID>', '<구역 ID>', '<칸 번호>', 'OPEN');

INSERT INTO dispatch_pickup_policy
    (zone_id, pickup_point_id, stop_seconds, cutoff_lead_seconds, revision)
VALUES ('<구역 ID>', '<승차 지점 ID>', <정차 시간>, <마감 여유 시간>, 1);

COMMIT;
```

기사 앱의 진입로별 혼잡도 목록에도 표시하려면 해당 구역의 진입로를
`entrances`에 등록한다. 배차 전에 실제 출발지에서 구역까지 도보 길찾기가
되고 차량 경로를 계산할 수 있는지도 확인한다.

## 워커 설정과 확인

배차 워커의 기존 환경 변수에 행사장 ID를 쉼표로 구분해 넣는다.
한 곳만 운영하면 기존처럼 `DISPATCH_SOLO_VENUE_ID=venue_jamsil`을 쓴다.

```text
DISPATCH_SOLO_VENUE_ID=venue_jamsil,venue_olympic_park
```

워커는 시작할 때 각 ID 앞뒤 공백을 지우고 빈 항목과 중복 항목을 경고한 뒤
건너뛴다. 설정이 없거나 남은 ID가 없으면 단독·일행 전용·예약의 승차 구역 공급을
끄고, 비용 버전(`DISPATCH_ROUTE_COST_VERSION`)이 비어 있어도 끈다.
DB에 없는 행사장 ID는 호출 처리 중 처음 발견할 때 한 번 경고한다.
구역이나 승차 정책이 없는 행사장은 다른 행사장 배차에 영향을 주지 않는다.

승객이 고른 구역이 있으면 그 구역만 쓴다. 설정 밖이거나 정책이 없으면
다른 구역으로 바꾸지 않고 보류한다. 선택이 없으면 도보 300초 이내에서
지금 열려 있고 통제되지 않은 구역 중 가장 빨리 갈 수 있는 곳의 행사장만 쓴다.
모두 닫혔으면 닫힌 구역까지 넣어 가장 가까운 행사장을 쓴다. 시간이 같으면 구역 ID가 앞선 쪽을
고른다. 두 행사장이 모두 가까워도 한 호출의 후보는 한 행사장에만 속한다.

## 외부 동승 켜기

`DISPATCH_POOL_VENUE_ID`에 행사장 ID를 넣으면 외부 동승의 첫 제안과 재등록이 함께 켜진다.
`DISPATCH_ROUTE_COST_VERSION`도 있어야 한다.

```text
DISPATCH_POOL_VENUE_ID=venue_jamsil
```

이 값은 행사장 하나만 받는다. 쉼표로 이으면 그 글자 전체를 한 ID로 읽어 어떤 구역도 찾지 못한다.
올림픽공원의 외부 동승은 아직 켤 수 없다.

승객 앱에서 각자 동의하는 화면(#588)이 나갈 때 함께 배포한다. 끌 때는 이 값을 지우고 다시 배포한다.
