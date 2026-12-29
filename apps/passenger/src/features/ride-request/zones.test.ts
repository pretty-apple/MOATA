import assert from 'node:assert/strict';
import { test } from 'node:test';

import { distance, koreanTime, minuteRange, won } from './format.ts';
import { chooseZone, zoneSeconds, type Zone } from './zones.ts';

const zone = (pickup_zone_id: string, more: Partial<Zone> = {}): Zone => ({
  pickup_zone_id, name: `${pickup_zone_id}구역`, is_closed: false, waiting_passenger_count: 12, entering_vehicle_count: 8, free_bay_count: 4,
  congestion_level: 'LOW', wait_seconds: 360, forecast_5m: { wait_seconds: 420, remaining_capacity: 6 }, forecast_10m: null, ...more,
});
const walks = [{ pickup_zone_id: 'B', walk_seconds: 240 }];

test('시점마다 대기 시간이 바뀌고, 예측이나 도보를 모르면 null이다', () => {
  assert.deepEqual(zoneSeconds(zone('B'), walks, 'now'), { walk: 240, wait: 360 });
  assert.deepEqual(zoneSeconds(zone('B'), walks, 'in5'), { walk: 240, wait: 420 });
  assert.deepEqual(zoneSeconds(zone('B'), walks, 'in10'), { walk: 240, wait: null });
  assert.deepEqual(zoneSeconds(zone('A', { wait_seconds: 0 }), walks, 'now'), { walk: null, wait: 0 });
});

test('고른 구역을 지키고, 통제됐거나 고르지 않았으면 추천 구역을 고른다', () => {
  const zones = [zone('A'), zone('B'), zone('C', { is_closed: true })];
  assert.equal(chooseZone('A', zones, 'B'), 'A');
  assert.equal(chooseZone(null, zones, 'B'), 'B');
  assert.equal(chooseZone('C', zones, 'B'), 'B');
  assert.equal(chooseZone('C', zones, null), null);
  assert.equal(chooseZone(null, zones, 'C'), null);
});

test('예상 요금이 null이면 0원이 아니라 확인 중으로 보인다', () => {
  assert.equal(won(null), '요금 확인 중');
  assert.equal(won(0), '0원');
  assert.equal(won(12000), '12,000원');
});

test('시간과 거리 표시', () => {
  assert.equal(minuteRange(480, 720), '8~12분');
  assert.equal(minuteRange(421, 480), '8분');
  assert.equal(distance(7800), '7.8km');
  assert.equal(distance(950), '950m');
  assert.equal(koreanTime('2026-12-27T15:05:00Z'), '00:05');
});
