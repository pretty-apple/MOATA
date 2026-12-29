import assert from 'node:assert/strict';
import { test } from 'node:test';

import { arrivalText, distanceText, isLate, nextCar, type Car } from './car-location.ts';

const at = (second: number) => new Date(Date.parse('2026-12-29T09:00:00Z') + second * 1000).toISOString();
const event = (data: object = {}, over: object = {}) => ({
  type: 'driver.location.updated', scope: 'TRIP', scope_id: 'T1', state_version: null,
  data: { trip_id: 'T1', seq: 5, recorded_at: at(10), lat: 37.5, lng: 127.07, heading_degrees: null, eta_seconds: null, ...data }, ...over,
});
const first = nextCar(null, event(), 'T1') as Car;

test('내 운행의 위치만 받는다', () => {
  assert.deepEqual(first, { seq: 5, recorded_at: at(10), lat: 37.5, lng: 127.07 });
  assert.equal(nextCar(null, event({ trip_id: 'T2' }), 'T1'), null);
  assert.equal(nextCar(null, event({}, { scope_id: 'T2' }), 'T1'), null);
  assert.equal(nextCar(null, event({}, { type: 'dispatch.assigned' }), 'T1'), null);
});

test('같은 것과 더 오래된 것은 버리고 새 측정만 바꾼다', () => {
  for (const old of [{}, { seq: 4 }, { seq: 9, recorded_at: at(9) }]) assert.equal(nextCar(first, event(old), 'T1'), first);
  assert.equal(nextCar(first, event({ seq: 6 }), 'T1')?.seq, 6);
  assert.equal(nextCar(first, event({ seq: 1, recorded_at: at(11) }), 'T1')?.recorded_at, at(11));
});

test('좌표나 시각이 이상하면 이전 위치를 지킨다', () => {
  for (const bad of [{ lat: null }, { lat: 91 }, { lng: 'x' }, { lng: -181 }, { recorded_at: 'soon' }, { seq: null }]) assert.equal(nextCar(first, event(bad), 'T1'), first);
  assert.equal(nextCar(first, { ...event(), data: null }, 'T1'), first);
});

test('15초를 넘기면 늦은 위치다', () => {
  assert.equal(isLate(first, Date.parse(at(25))), false);
  assert.equal(isLate(first, Date.parse(at(25)) + 1), true);
  assert.equal(isLate(first, null), true);
});

test('거리와 도착 예상을 짧게 적는다', () => {
  assert.equal(distanceText(first, { lat: 37.5, lng: 127.07 }), '바로 근처');
  assert.equal(distanceText(first, { lat: 37.503, lng: 127.07 }), '직선으로 약 330m');
  assert.equal(distanceText(first, { lat: 37.52, lng: 127.07 }), '직선으로 약 2.2km');
  assert.equal(distanceText(first, {}), null);
  assert.deepEqual([null, undefined, 0, 59, 61].map(arrivalText), [null, null, '곧 도착', '곧 도착', '약 2분 뒤']);
});
