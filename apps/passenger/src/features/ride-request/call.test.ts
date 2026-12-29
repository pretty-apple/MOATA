import assert from 'node:assert/strict';
import { test } from 'node:test';

import { callBody, createApply, createdCall, isRouteConflict } from './call.ts';
import { confirmHref, readRideConditions, readRidePlan, soloConditions, type RideConditions, type RidePlan } from './handoff.ts';

const plan: RidePlan = {
  origin: { name: '잠실종합운동장', address: '서울 송파구 올림픽로 25', lat: 37.5154, lng: 127.0731 },
  destination: { name: '강남역 11번 출구', address: '서울 강남구 강남대로 지하396', lat: 37.4979, lng: 127.0276 },
  pickupZone: { pickupZoneId: 'zone_b', pickupZoneName: 'B구역 · 동문' },
};
const conditions: RideConditions = {
  mode: 'EXTERNAL_POOL', taxiType: 'MEDIUM', headcount: 1, readyInMinutes: 5, waitLimitMinutes: 15,
  walkLimitMinutes: 8, detourLimitMinutes: 10, maxSize: 3, genderRule: 'SAME_GENDER',
};
const AT = '2026-12-28T13:05:00Z';
const sent = (value: unknown) => JSON.parse(JSON.stringify(value));

test('POST /calls 본문은 명세의 칸 이름을 쓰고, 없는 선택값은 보내지 않는다', () => {
  assert.deepEqual(sent(callBody(plan, conditions, 'pm_1', AT)), {
    mode: 'EXTERNAL_POOL', origin: plan.origin, destination: plan.destination, preferred_zone_id: 'zone_b', taxi_type: 'MEDIUM', headcount: 1,
    ready_at: '2026-12-28T13:05:00Z', gender_rule: 'SAME_GENDER', walk_limit_minutes: 8, wait_limit_minutes: 15, detour_limit_minutes: 10, max_size: 3,
    payment_type: 'CARD', method_id: 'pm_1',
  });
  const party = sent(callBody({ ...plan, pickupZone: null }, { ...conditions, mode: 'PARTY_ONLY', headcount: 2, groupId: 'pty_10', routePlanId: 'rtp_8' }, 'pm_1', AT));
  assert.equal('preferred_zone_id' in party, false);
  assert.deepEqual([party.group_id, party.route_plan_id], ['pty_10', 'rtp_8']);
});

test('혼자 타기는 일반 택시와 카드로만 신청하고, 동승 조건과 일행을 보내지 않는다', () => {
  assert.deepEqual(sent(callBody(plan, soloConditions(2, 5), 'pm_1', AT)), {
    mode: 'SOLO', origin: plan.origin, destination: plan.destination, preferred_zone_id: 'zone_b', taxi_type: 'MEDIUM', headcount: 2,
    ready_at: '2026-12-28T13:05:00Z', wait_limit_minutes: 15, payment_type: 'CARD', method_id: 'pm_1',
  });
});

test('주소로 넘겨받은 값으로 다시 만들어도 본문이 글자까지 같다. 그래야 재시도가 같은 멱등키를 쓴다', () => {
  const first = JSON.stringify(callBody(plan, conditions, 'pm_1', AT));
  const { params } = confirmHref(plan, conditions);
  assert.equal(JSON.stringify(callBody(readRidePlan(params)!, readRideConditions(params)!, 'pm_1', AT)), first);
  assert.notEqual(JSON.stringify(callBody(plan, conditions, 'pm_2', AT)), first);
});

test('응답의 state_version 0을 그대로 넘긴다', () => {
  assert.deepEqual(createdCall({ call_id: 'call_1001', state_version: 0 }), { callId: 'call_1001', stateVersion: 0 });
});

test('경로가 바뀐 409만 P06으로 보낸다', () => {
  const failed = (code: string) => Object.assign(new Error('거절'), { status: 409, code });
  assert.equal(isRouteConflict(failed('ROUTE_VERSION_CONFLICT')), true);
  for (const e of [failed('ACTIVE_CALL_EXISTS'), new Error('끊김'), null]) assert.equal(isRouteConflict(e), false);
});

/** answers를 차례로 답한다. 숫자는 그 상태의 오류, 0은 통신 오류다. */
function phone(...answers: (number | string)[]) {
  const times: string[] = [];
  const clock = { now: Date.parse('2026-12-28T13:00:00.900Z') };
  const apply = createApply(async (body) => {
    times.push(body.ready_at.slice(11));
    const answer = answers.shift();
    if (typeof answer === 'number') throw Object.assign(new Error('실패'), { status: answer });
    return answer;
  }, () => clock.now);
  return { times, clock, apply: (methodId = 'pm_1') => apply(plan, conditions, methodId) };
}

test('준비 시각은 신청을 누를 때 정하고, 거절된 뒤에 다시 누르면 새로 정한다', async () => {
  const { times, clock, apply } = phone(409, 'call_1');
  await assert.rejects(apply());
  clock.now += 60_000;
  assert.equal(await apply(), 'call_1');
  assert.deepEqual(times, ['13:05:00Z', '13:06:00Z']);
});

test('답을 받지 못한 신청은 시간이 지나도 같은 준비 시각으로 다시 보낸다', async () => {
  for (const lost of [0, 200, 500]) {
    const { times, clock, apply } = phone(lost, lost, 'call_1');
    await assert.rejects(apply());
    clock.now += 60_000;
    await assert.rejects(apply());
    assert.equal(await apply(), 'call_1');
    assert.deepEqual(times, ['13:05:00Z', '13:05:00Z', '13:05:00Z']);
  }
});

test('다시 보낸 신청이 400이면 접수되지 않은 것이라 새 시각으로 한 번만 더 보낸다', async () => {
  const late = phone(0, 400, 'call_1');
  await assert.rejects(late.apply());
  late.clock.now += 60_000;
  assert.equal(await late.apply(), 'call_1');
  assert.deepEqual(late.times, ['13:05:00Z', '13:05:00Z', '13:06:00Z']);

  const refused = phone(0, 400, 400);
  await assert.rejects(refused.apply());
  await assert.rejects(refused.apply());
  assert.equal(refused.times.length, 3);
});

test('처음 보낸 신청의 400과 다시 보낸 신청의 409는 자동으로 다시 보내지 않는다', async () => {
  const first = phone(400);
  await assert.rejects(first.apply());
  assert.equal(first.times.length, 1);
  const conflict = phone(0, 409);
  await assert.rejects(conflict.apply());
  await assert.rejects(conflict.apply());
  assert.equal(conflict.times.length, 2);
});

test('답을 받지 못했어도 카드를 바꾸면 새 신청이다', async () => {
  const { times, clock, apply } = phone(0, 'call_1');
  await assert.rejects(apply());
  clock.now += 60_000;
  await apply('pm_2');
  assert.deepEqual(times, ['13:05:00Z', '13:06:00Z']);
});
