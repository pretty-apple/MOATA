import assert from 'node:assert/strict';
import { test } from 'node:test';

import { readPartyConditions, readPartyPlan } from './conditions.ts';
import {
  conditionsHref, confirmHref, matchingHref, partyRouteHref, pickupZoneHref, readCreatedCall, readIsSolo, readRideConditions, readRidePlan, readReservation, readRideRoute, rebookHref, reservationHref, soloConditions, soloHref,
  type RideConditions, type RidePlan,
} from './handoff.ts';

const origin = { name: '잠실종합운동장', address: '서울 송파구 올림픽로 25', lat: 37.5154, lng: 127.0731 };
const destination = { name: '강남역 11번 출구', address: '서울 강남구 강남대로 지하396', lat: 37.4979, lng: 127.0276 };
const plan: RidePlan = { origin, destination, pickupZone: { pickupZoneId: 'zone_b', pickupZoneName: 'B구역 · 동문' } };
const conditions: RideConditions = {
  mode: 'EXTERNAL_POOL', taxiType: 'MEDIUM', headcount: 1, readyInMinutes: 5, waitLimitMinutes: 15,
  walkLimitMinutes: 8, detourLimitMinutes: 0, maxSize: 3, genderRule: 'SAME_GENDER', groupId: undefined, routePlanId: undefined,
};

test('P02 → P03 → P04로 출발지, 목적지, 승차 구역이 그대로 넘어간다', () => {
  assert.deepEqual(readRideRoute(pickupZoneHref({ origin, destination }).params), { origin, destination });
  const href = conditionsHref(plan);
  assert.equal(href.pathname, '/ride-request/conditions');
  assert.ok(Object.values(href.params).every((value) => typeof value === 'string'));
  assert.deepEqual(readRidePlan(href.params), plan);
});

test('다시 예약할 때 경유지, 차종, 인원이 넘어가고, 새 예약은 처음 값이다', () => {
  const via = { name: '선릉역', address: '서울 강남구 테헤란로 340', lat: 37.5045, lng: 127.049 };
  const { params } = rebookHref({ origin, destination, via, taxi_type: 'DELUXE', headcount: 3, call_id: 'call_1' });
  assert.deepEqual(readRideRoute(params), { origin, destination });
  assert.deepEqual(readReservation(params), { via, taxiType: 'DELUXE', headcount: 3, parentCallId: 'call_1' });
  const fresh = { via: null, taxiType: 'MEDIUM', headcount: 1, parentCallId: undefined };
  assert.deepEqual(readReservation(reservationHref({ origin, destination }).params), fresh);
  assert.deepEqual(readReservation({ taxiType: 'LARGE', headcount: '9' }), fresh);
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
  for (const [name, value] of [['mode', 'ALONE'], ['taxiType', undefined], ['headcount', '0'], ['headcount', '1.5'], ['readyInMinutes', undefined], ['readyInMinutes', '7'], ['waitLimitMinutes', undefined], ['genderRule', undefined]] as const) {
    assert.equal(readRideConditions({ ...params, [name]: value }), null, name);
  }
  assert.ok(readRideConditions({ ...params, mode: 'PARTY_ONLY', genderRule: undefined }));
});

test('혼자 타기는 P03에서 P04를 건너뛰고 P07로 간다. 같이 타기는 그대로다', () => {
  assert.equal(readIsSolo(pickupZoneHref({ origin, destination }).params), false);
  const zone = pickupZoneHref({ origin, destination }, true);
  assert.equal(zone.pathname, '/ride-request/pickup-zone');
  assert.equal(readIsSolo(zone.params), true);
  assert.deepEqual(readRideRoute(zone.params), { origin, destination });
  const { pathname, params } = soloHref(plan);
  assert.equal(pathname, '/ride-request/confirm');
  assert.deepEqual(readRidePlan(params), plan);
  assert.deepEqual(readRideConditions(params), soloConditions(1, 0));
});

test('혼자 타기는 1~4명만 받고, 주소에 남은 동승 조건과 일행은 버린다', () => {
  const { params } = confirmHref(plan, soloConditions(4, 5));
  assert.deepEqual(readRideConditions(params), soloConditions(4, 5));
  const stale = { ...params, taxiType: 'LARGE', waitLimitMinutes: '3', maxSize: '3', genderRule: 'SAME_GENDER', groupId: 'pty_10', routePlanId: 'rtp_8' };
  assert.deepEqual(readRideConditions(stale), soloConditions(4, 5));
  for (const [name, value] of [['headcount', '0'], ['headcount', '5'], ['headcount', undefined], ['readyInMinutes', '7'], ['readyInMinutes', undefined]] as const) {
    assert.equal(readRideConditions({ ...params, [name]: value }), null, name);
  }
});

test('혼자 타기의 대기 한도는 언제 출발하든 출발 가능 시각부터 10분이다', () => {
  for (const ready of [0, 5, 10] as const) assert.equal(soloConditions(1, ready).waitLimitMinutes - ready, 10);
});

test('준비 시각은 고른 값만 넘어간다. 0은 지금이다', () => {
  for (const readyInMinutes of [0, 5, 10] as const) {
    const { params } = confirmHref(plan, { ...conditions, readyInMinutes });
    assert.equal(params.readyInMinutes, String(readyInMinutes));
    assert.equal(readRideConditions(params)?.readyInMinutes, readyInMinutes);
  }
});

test('P07 → P06: 일행과 조건은 넘기고, 바뀌기 전 경로 번호는 넘기지 않는다', () => {
  const party = { ...conditions, headcount: 2, groupId: 'pty_10', routePlanId: 'rtp_8' };
  const { pathname, params } = partyRouteHref(plan, party);
  assert.equal(pathname, '/ride-request/party-route');
  assert.equal('routePlanId' in params, false);
  assert.deepEqual(readRidePlan(params), plan);
  assert.deepEqual(readRideConditions(params), { ...party, routePlanId: undefined });
});

const partyOnly: RideConditions = {
  mode: 'PARTY_ONLY', taxiType: 'MEDIUM', headcount: 2, readyInMinutes: 5, waitLimitMinutes: 10, walkLimitMinutes: 8, detourLimitMinutes: 10, groupId: 'pty_10',
};

test('P04, P06, P07은 빈 주소, 겹친 값, 범위 밖 좌표, 같은 두 장소를 받지 않는다', () => {
  const { params } = conditionsHref(plan);
  assert.deepEqual(readPartyPlan(params), plan);
  assert.deepEqual(readPartyPlan(conditionsHref({ origin, destination, pickupZone: null }).params), { origin, destination, pickupZone: null });
  for (const changes of [
    { originAddress: undefined }, { destinationAddress: ' ' }, { originName: '가'.repeat(101) }, { originAddress: '가'.repeat(201) },
    { originLat: '90.1' }, { destinationLng: '-180.1' }, { originLat: ['37.5154', '37.5154'] }, { destinationName: ['강남역'] },
    { destinationLat: params.originLat, destinationLng: params.originLng }, { pickupZoneName: undefined }, { pickupZoneId: undefined }, { pickupZoneId: ' ' },
  ]) assert.equal(readPartyPlan({ ...params, ...changes }), null, JSON.stringify(changes));
  // 다른 화면이 쓰는 기존 읽기는 그대로다
  assert.equal(readRidePlan({ ...params, originAddress: undefined })?.origin.address, '');
});

test('P06과 P07은 일행끼리 타는 중형 2~3명과 고를 수 있는 한도만 받는다', () => {
  const { params } = partyRouteHref(plan, partyOnly);
  assert.deepEqual(readPartyConditions(params), { ...partyOnly, genderRule: undefined, maxSize: undefined, routePlanId: undefined });
  assert.ok(readPartyConditions({ ...params, headcount: '3' }));
  for (const changes of [
    { mode: 'EXTERNAL_POOL', genderRule: 'SAME_GENDER' }, { taxiType: 'LARGE' }, { headcount: '1' }, { headcount: '4' }, { groupId: undefined }, { groupId: ' ' },
    { walkLimitMinutes: undefined }, { walkLimitMinutes: '4' }, { waitLimitMinutes: undefined }, { waitLimitMinutes: '7' }, { waitLimitMinutes: '5' },
    { detourLimitMinutes: undefined }, { detourLimitMinutes: '0' }, { readyInMinutes: undefined }, { readyInMinutes: '10' }, { headcount: ['2', '2'] },
  ]) assert.equal(readPartyConditions({ ...params, ...changes }), null, JSON.stringify(changes));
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
