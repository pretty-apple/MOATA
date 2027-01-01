import assert from 'node:assert/strict';
import { test } from 'node:test';

import { overviewCamera, placeOnScreen, placeOnTilted } from '../navigation/map-props.ts';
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

test('길 안내 지도는 차 앞쪽을 위로, 멀수록 촘촘하게 놓는다', () => {
  const north = (meters: number) => ({ lat: 37.5 + meters / 111_195, lng: 127 });
  const see = (point: { lat: number; lng: number }, heading: number, above = 0) => placeOnTilted(point, { ...north(0), heading }, 390, 500, above)!;
  const [here, near, far] = [0, 100, 200].map((one) => see(north(one), 0));
  assert.deepEqual([here.x, near.x, far.x], [195, 195, 195]);
  assert.ok(here.y > 250 && here.y < 400 && near.y < here.y && far.y < near.y && here.y - near.y > near.y - far.y);
  assert.ok(see(north(100), 90).x < 195 && see(north(100), 270).x > 195);
  assert.ok(see(north(50), 0, 20).y < see(north(50), 0).y);
  assert.equal(placeOnTilted(north(-2000), { ...north(0), heading: 0 }, 390, 500), null);
});
