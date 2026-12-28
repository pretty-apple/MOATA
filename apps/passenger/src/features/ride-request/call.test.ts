import assert from 'node:assert/strict';
import { test } from 'node:test';

import { callBody, createdCall } from './call.ts';
import { confirmHref, readRideConditions, readRidePlan, type RideConditions, type RidePlan } from './handoff.ts';

const plan: RidePlan = {
  origin: { name: '잠실종합운동장', address: '서울 송파구 올림픽로 25', lat: 37.5154, lng: 127.0731 },
  destination: { name: '강남역 11번 출구', address: '서울 강남구 강남대로 지하396', lat: 37.4979, lng: 127.0276 },
  pickupZone: { pickupZoneId: 'zone_b', pickupZoneName: 'B구역 · 동문' },
};
const conditions: RideConditions = {
  mode: 'EXTERNAL_POOL', taxiType: 'MEDIUM', headcount: 1, readyAt: '2026-12-28T13:05:00Z', waitLimitMinutes: 15,
  walkLimitMinutes: 8, detourLimitMinutes: 10, maxSize: 3, genderRule: 'SAME_GENDER',
};
const sent = (value: unknown) => JSON.parse(JSON.stringify(value));

test('POST /calls 본문은 명세의 칸 이름을 쓰고, 없는 선택값은 보내지 않는다', () => {
  assert.deepEqual(sent(callBody(plan, conditions, 'pm_1')), {
    mode: 'EXTERNAL_POOL', origin: plan.origin, destination: plan.destination, preferred_zone_id: 'zone_b', taxi_type: 'MEDIUM', headcount: 1,
    ready_at: '2026-12-28T13:05:00Z', gender_rule: 'SAME_GENDER', walk_limit_minutes: 8, wait_limit_minutes: 15, detour_limit_minutes: 10, max_size: 3,
    payment_type: 'CARD', method_id: 'pm_1',
  });
  const party = sent(callBody({ ...plan, pickupZone: null }, { ...conditions, mode: 'PARTY_ONLY', headcount: 2, groupId: 'pty_10', routePlanId: 'rtp_8' }, 'pm_1'));
  assert.equal('preferred_zone_id' in party, false);
  assert.deepEqual([party.group_id, party.route_plan_id], ['pty_10', 'rtp_8']);
});

test('주소로 넘겨받은 값으로 다시 만들어도 본문이 글자까지 같다. 그래야 재시도가 같은 멱등키를 쓴다', () => {
  const first = JSON.stringify(callBody(plan, conditions, 'pm_1'));
  const { params } = confirmHref(plan, conditions);
  assert.equal(JSON.stringify(callBody(readRidePlan(params)!, readRideConditions(params)!, 'pm_1')), first);
  assert.notEqual(JSON.stringify(callBody(plan, conditions, 'pm_2')), first);
});

test('응답의 state_version 0을 그대로 넘긴다', () => {
  assert.deepEqual(createdCall({ call_id: 'call_1001', state_version: 0 }), { callId: 'call_1001', stateVersion: 0 });
});
