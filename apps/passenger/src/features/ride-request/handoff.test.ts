import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  conditionsHref, confirmHref, matchingHref, pickupZoneHref, readCreatedCall, readRideConditions, readRidePlan, readRideRoute,
  type RideConditions, type RidePlan,
} from './handoff.ts';

const origin = { name: '잠실종합운동장', address: '서울 송파구 올림픽로 25', lat: 37.5154, lng: 127.0731 };
const destination = { name: '강남역 11번 출구', address: '서울 강남구 강남대로 지하396', lat: 37.4979, lng: 127.0276 };
const plan: RidePlan = { origin, destination, pickupZone: { pickupZoneId: 'zone_b', pickupZoneName: 'B구역 · 동문' } };
const conditions: RideConditions = {
  mode: 'EXTERNAL_POOL', taxiType: 'MEDIUM', headcount: 1, readyAt: '2026-12-28T13:05:00Z', waitLimitMinutes: 15,
  walkLimitMinutes: 8, detourLimitMinutes: 0, maxSize: 3, genderRule: 'SAME_GENDER', groupId: undefined, routePlanId: undefined,
};

test('P02 → P03 → P04로 출발지, 목적지, 승차 구역이 그대로 넘어간다', () => {
  assert.deepEqual(readRideRoute(pickupZoneHref({ origin, destination }).params), { origin, destination });
  const href = conditionsHref(plan);
  assert.equal(href.pathname, '/ride-request/conditions');
  assert.ok(Object.values(href.params).every((value) => typeof value === 'string'));
  assert.deepEqual(readRidePlan(href.params), plan);
});

test('승차 구역을 고르지 않아도 넘어가고, 받는 쪽은 null을 받는다', () => {
  const href = conditionsHref({ origin, destination, pickupZone: null });
  assert.equal('pickupZoneId' in href.params, false);
  assert.deepEqual(readRidePlan(href.params), { origin, destination, pickupZone: null });
});

test('좌표 0은 값이고, 빠졌거나 숫자가 아닌 좌표는 받지 않는다', () => {
  const { params } = pickupZoneHref({ origin: { ...origin, lat: 0, lng: 0 }, destination });
  assert.equal(readRideRoute(params)?.origin.lat, 0);
  for (const bad of [undefined, '', ' ', 'abc', 'NaN', 'Infinity']) assert.equal(readRideRoute({ ...params, destinationLat: bad }), null);
  assert.equal(readRidePlan({}), null);
});

test('P04의 조건이 P07로 그대로 넘어간다. 우회 0분도 남는다', () => {
  const { params } = confirmHref(plan, conditions);
  assert.deepEqual(readRidePlan(params), plan);
  assert.deepEqual(readRideConditions(params), conditions);
  assert.equal(params.detourLimitMinutes, '0');
  assert.equal('groupId' in params, false);
});

test('꼭 필요한 조건이 없거나 틀리면 P07이 신청하지 않게 null이다', () => {
  const { params } = confirmHref(plan, conditions);
  for (const [name, value] of [['mode', 'SOLO'], ['taxiType', undefined], ['headcount', '0'], ['headcount', '1.5'], ['readyAt', '지금'], ['waitLimitMinutes', undefined], ['genderRule', undefined]] as const) {
    assert.equal(readRideConditions({ ...params, [name]: value }), null, name);
  }
  assert.ok(readRideConditions({ ...params, mode: 'PARTY_ONLY', genderRule: undefined }));
});

test('P07 → P18: state_version 0은 0으로 넘어가고, 없을 때만 null이다', () => {
  const href = matchingHref({ callId: 'call_1001', stateVersion: 0 });
  assert.deepEqual(href, { pathname: '/calls/[callId]/matching', params: { callId: 'call_1001', stateVersion: '0' } });
  assert.deepEqual(readCreatedCall(href.params), { callId: 'call_1001', stateVersion: 0 });
  assert.deepEqual(readCreatedCall(matchingHref({ callId: 'call_1001', stateVersion: 7 }).params), { callId: 'call_1001', stateVersion: 7 });
  assert.deepEqual(readCreatedCall({ callId: 'call_1001' }), { callId: 'call_1001', stateVersion: null });
  for (const bad of ['', '-1', '1.5', 'null']) assert.equal(readCreatedCall({ callId: 'call_1001', stateVersion: bad })?.stateVersion, null);
  assert.equal(readCreatedCall({ stateVersion: '0' }), null);
});
