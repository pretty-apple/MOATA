import assert from 'node:assert/strict';
import { test } from 'node:test';

import { overviewCamera, placeOnScreen } from '../navigation/map-props.ts';
import { focusOf, nearestZone, type Zone } from './rules.ts';

const zone = (id: string, lng: number, is_closed = false): Zone => ({ pickup_zone_id: id, name: id, lat: 37.5154, lng, is_closed });
const here = { lat: 37.5154, lng: 127.0731 };
const zones = [zone('far', 127.08), zone('near', 127.074), zone('closed', 127.0731, true), zone('busan', 129.1)];

test('열려 있는 승차장 가운데 가장 가까운 곳을 고른다', () => {
  assert.equal(nearestZone(zones, here)?.pickup_zone_id, 'near');
  assert.equal(nearestZone(zones, null), null);
  assert.equal(nearestZone([zone('busan', 129.1)], here), null);
});

test('지도는 내 위치와 가까운 승차장이 함께 보이게 맞춘다', () => {
  assert.deepEqual(focusOf([zones[0], zones[3]], here), [here, zones[0]]);
  assert.equal(focusOf([], null).length, 1);
  assert.deepEqual(focusOf(zones, null), zones);
});

test('맞춘 지도 안에 승차장이 모두 들어온다', () => {
  const points = [here, zones[0], zones[1]];
  const camera = overviewCamera(points, 390, 420);
  for (const { x, y } of points.map((point) => placeOnScreen(point, camera, 390, 420))) assert.ok(x > 0 && x < 390 && y > 40 && y < 402, `${x},${y}`);
});
