import assert from 'node:assert/strict';
import { test } from 'node:test';

import { readPartyConditions, readPartyPlan } from './conditions.ts';
import {
  conditionsHref, confirmHref, destinationHref, matchingHref, partyRouteHref, PATHS, readCreatedCall, readRideConditions, readRideRoute, readRideStart, rebookHref, rideHref, soloConditions,
  type RideConditions, type RideRoute,
} from './handoff.ts';

const origin = { name: '잠실종합운동장', address: '서울 송파구 올림픽로 25', lat: 37.5154, lng: 127.0731 };
const destination = { name: '강남역 11번 출구', address: '서울 강남구 강남대로 지하396', lat: 37.4979, lng: 127.0276 };
const plan: RideRoute = { origin, destination };
const conditions: RideConditions = {
  mode: 'EXTERNAL_POOL', taxiType: 'MEDIUM', headcount: 1, waitLimitMinutes: 15,
  walkLimitMinutes: 8, detourLimitMinutes: 0, maxSize: 3, genderRule: 'SAME_GENDER', groupId: undefined, routePlanId: undefined,
};

test('P02 → P04로 출발지와 목적지가 그대로 넘어가고, 승차장과 출발 가능 시각은 넘기지 않는다', () => {
  const href = conditionsHref(plan);
  assert.equal(href.pathname, '/ride-request/conditions');
  assert.ok(Object.values(href.params).every((value) => typeof value === 'string'));
  assert.deepEqual(readRideRoute(href.params), plan);
  const { params } = confirmHref(plan, conditions);
  for (const name of ['pickupZoneId', 'pickupZoneName', 'readyInMinutes']) assert.equal(name in params, false, name);
});

test('다시 예약하면 시트의 예약이 경유지, 차종, 인원과 원호출 번호를 받아 열린다', () => {
  const via = { name: '선릉역', address: '서울 강남구 테헤란로 340', lat: 37.5045, lng: 127.049 };
  const { pathname, params } = rebookHref({ origin, destination, via, taxi_type: 'DELUXE', headcount: 3, call_id: 'call_1' });
  assert.equal(pathname, PATHS.route);
  assert.deepEqual(readRideStart(params), { route: plan, destination, kind: 'RESERVATION', via, taxiType: 'DELUXE', headcount: 3, parentCallId: 'call_1' });
});

test('시트는 고른 방식으로 열리고, 처음이거나 틀린 값이면 일반 호출의 처음 값이다', () => {
  const fresh = { route: null, destination: null, kind: 'SOLO', via: null, taxiType: 'MEDIUM', headcount: 1, parentCallId: undefined };
  assert.deepEqual(readRideStart({}), fresh);
  assert.deepEqual(readRideStart({ kind: 'TAXI', taxiType: 'LARGE', headcount: '9' }), fresh);
  for (const kind of ['SOLO', 'PARTY', 'RESERVATION'] as const) {
    assert.deepEqual(readRideStart(rideHref(kind).params), { ...fresh, kind });
    assert.deepEqual(readRideStart(rideHref(kind, plan, 2).params), { ...fresh, kind, route: plan, destination, headcount: 2 });
  }
  assert.deepEqual(readRideStart(destinationHref(destination).params), { ...fresh, destination });
});

test('좌표 0은 값이고, 빠졌거나 숫자가 아닌 좌표는 받지 않는다', () => {
  const { params } = conditionsHref({ origin: { ...origin, lat: 0, lng: 0 }, destination });
  assert.equal(readRideRoute(params)?.origin.lat, 0);
  for (const bad of [undefined, '', ' ', 'abc', 'NaN', 'Infinity']) assert.equal(readRideRoute({ ...params, destinationLat: bad }), null);
  assert.equal(readRideRoute({}), null);
});

test('P04의 조건이 P07로 그대로 넘어간다. 우회 0분도 남는다', () => {
  const { params } = confirmHref(plan, conditions);
  assert.deepEqual(readRideRoute(params), plan);
  assert.deepEqual(readRideConditions(params), conditions);
  assert.equal(params.detourLimitMinutes, '0');
  assert.equal('groupId' in params, false);
});

test('꼭 필요한 조건이 없거나 틀리면 P07이 신청하지 않게 null이다', () => {
  const { params } = confirmHref(plan, conditions);
  for (const [name, value] of [['mode', 'ALONE'], ['mode', 'SOLO'], ['taxiType', undefined], ['headcount', '0'], ['headcount', '1.5'], ['waitLimitMinutes', undefined], ['genderRule', undefined]] as const) {
    assert.equal(readRideConditions({ ...params, [name]: value }), null, name);
  }
  assert.ok(readRideConditions({ ...params, mode: 'PARTY_ONLY', genderRule: undefined }));
});

test('일반 호출의 대기 한도는 10분이다', () => {
  for (const headcount of [1, 4]) assert.deepEqual(soloConditions(headcount), { mode: 'SOLO', taxiType: 'MEDIUM', headcount, waitLimitMinutes: 10 });
});

test('P07 → P06: 일행과 조건은 넘기고, 바뀌기 전 경로 번호는 넘기지 않는다', () => {
  const party = { ...conditions, headcount: 2, groupId: 'pty_10', routePlanId: 'rtp_8' };
  const { pathname, params } = partyRouteHref(plan, party);
  assert.equal(pathname, '/ride-request/party-route');
  assert.equal('routePlanId' in params, false);
  assert.deepEqual(readRideRoute(params), plan);
  assert.deepEqual(readRideConditions(params), { ...party, routePlanId: undefined });
});

const partyOnly: RideConditions = {
  mode: 'PARTY_ONLY', taxiType: 'MEDIUM', headcount: 2, waitLimitMinutes: 10, walkLimitMinutes: 8, detourLimitMinutes: 10, groupId: 'pty_10',
};

test('P04, P06, P07은 빈 주소, 겹친 값, 범위 밖 좌표, 같은 두 장소를 받지 않는다', () => {
  const { params } = conditionsHref(plan);
  assert.deepEqual(readPartyPlan(params), plan);
  for (const changes of [
    { originAddress: undefined }, { destinationAddress: ' ' }, { originName: '가'.repeat(101) }, { originAddress: '가'.repeat(201) },
    { originLat: '90.1' }, { destinationLng: '-180.1' }, { originLat: ['37.5154', '37.5154'] }, { destinationName: ['강남역'] },
    { destinationLat: params.originLat, destinationLng: params.originLng },
  ]) assert.equal(readPartyPlan({ ...params, ...changes }), null, JSON.stringify(changes));
  // 다른 화면이 쓰는 기존 읽기는 그대로다
  assert.equal(readRideRoute({ ...params, originAddress: undefined })?.origin.address, '');
});

test('P06과 P07은 일행끼리 타는 중형 2~3명과 고를 수 있는 한도만 받는다', () => {
  const { params } = partyRouteHref(plan, partyOnly);
  assert.deepEqual(readPartyConditions(params), { ...partyOnly, genderRule: undefined, maxSize: undefined, routePlanId: undefined });
  assert.ok(readPartyConditions({ ...params, headcount: '3' }));
  for (const changes of [
    { mode: 'EXTERNAL_POOL', genderRule: 'SAME_GENDER' }, { taxiType: 'LARGE' }, { headcount: '1' }, { headcount: '4' }, { groupId: undefined }, { groupId: ' ' },
    { walkLimitMinutes: undefined }, { walkLimitMinutes: '4' }, { waitLimitMinutes: undefined }, { waitLimitMinutes: '7' },
    { detourLimitMinutes: undefined }, { detourLimitMinutes: '0' }, { headcount: ['2', '2'] },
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
