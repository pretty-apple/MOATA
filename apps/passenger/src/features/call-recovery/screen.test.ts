import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { CallDetail, State, View } from './recovery.ts';
import { callTabHref, claimFirstOpen, claimUnpaidLookup, endUnpaidLookup, isWaitOver, ongoingId, textOf, watchOf } from './screen.ts';

const LIMIT = '2026-12-28T00:10:00Z';
const BEFORE = Date.parse(LIMIT) - 1;
const PLACE = { name: '잠실', address: null, lat: 37.5, lng: 127 };
const detail = (over: object = {}) =>
  ({
    call_id: 'call_1', mode: 'EXTERNAL_POOL', status: 'REQUESTED', origin: PLACE, destination: { ...PLACE, name: '문정역' }, headcount: 2,
    requested_at: '2026-12-28T00:00:00Z', wait_limit_at: LIMIT, state_version: 0,
    condition: { taxi_type: 'MEDIUM', gender_rule: 'SAME_GENDER', walk_limit_minutes: 8, wait_limit_minutes: 10, detour_limit_minutes: 10, max_size: 3 },
    agreed_cap_krw: null, trip_id: null, end_reason: null, ...over,
  }) as CallDetail;
const at = (view: object, call: CallDetail | null = detail()) => ({ view: { callId: 'call_1', ...view } as View, detail: call }) satisfies Pick<State, 'view' | 'detail'>;
const title = (state: ReturnType<typeof at>, now: number | null = BEFORE) => textOf(state, now).title;

test('찾는 중이던 호출은 대기 한도 정각부터 끝났다고 알린다', () => {
  const searching = at({ stage: 'SEARCHING' });
  assert.equal(title(searching, BEFORE), '같이 탈 사람을 찾고 있어요');
  assert.equal(title(searching, BEFORE + 1), '기다리는 시간이 끝났어요');
  assert.equal(isWaitOver(searching, null), false); // 서버 시각을 모르면 짐작하지 않는다
  assert.equal(isWaitOver(at({ stage: 'SEARCHING' }, detail({ wait_limit_at: null })), BEFORE + 1), false);
});

test('제안을 받았거나 배정된 호출은 대기 한도가 지나도 끝났다고 하지 않는다', () => {
  for (const stage of ['PROPOSAL', 'WAITING', 'PICKUP', 'RIDING']) assert.equal(isWaitOver(at({ stage }), BEFORE + 1), false, stage);
});

test('이용 중인 호출만 다시 열 수 있다', () => {
  for (const stage of ['SEARCHING', 'PROPOSAL', 'WAITING', 'PICKUP', 'RIDING']) assert.equal(ongoingId(at({ stage })), 'call_1', stage);
  for (const stage of ['IDLE', 'NONE', 'LOADING', 'LEFT', 'ENDED', 'RECHECK', 'FAILED', 'UNAVAILABLE', 'INVALID']) assert.equal(ongoingId(at({ stage })), null, stage);
  assert.equal(ongoingId(at({ stage: 'LEFT', status: 'ALIGHTED' })), 'call_1');
  assert.equal(ongoingId(at({ stage: 'LEFT', status: 'NO_SHOW' })), null);
});

test('끝난 이유와 볼 수 없는 이유를 구분해 알린다', () => {
  const ended = (status: string) => title(at({ stage: 'ENDED', status, reason: null }));
  assert.deepEqual(['COMPLETED', 'CANCELED', 'UNMATCHED', 'NO_SHOW', 'NEW'].map(ended), [
    '이용을 마쳤어요', '취소된 호출이에요', '택시를 찾지 못했어요', '탑승하지 않아 끝난 호출이에요', '끝난 호출이에요',
  ]);
  assert.equal(title(at({ stage: 'LEFT', status: 'ALIGHTED' })), '하차했어요');
  assert.equal(title(at({ stage: 'LEFT', status: 'NO_SHOW' })), '탑승하지 않은 이용이에요');
  assert.equal(title(at({ stage: 'UNAVAILABLE', code: 'NOT_CALL_MEMBER' }, null)), '이 호출의 일행만 볼 수 있어요');
  assert.equal(title(at({ stage: 'UNAVAILABLE', code: 'CALL_NOT_FOUND' }, null)), '호출을 찾을 수 없어요');
});

test('불러오지 못하면 마지막으로 확인한 시각이 있을 때만 함께 알린다', () => {
  assert.equal(textOf(at({ stage: 'FAILED', checkedAt: null }, null), null).note, '인터넷 연결을 확인해 주세요.');
  assert.match(textOf(at({ stage: 'FAILED', checkedAt: Date.parse(LIMIT) }, null), null).note!, /09:10이에요/);
});

test('이용 중에는 15초, 어긋나거나 실패하면 5초마다 확인하고 끝나면 멈춘다', () => {
  const every = (stage: string) => watchOf(at({ stage })).every;
  assert.deepEqual(['SEARCHING', 'PROPOSAL', 'WAITING', 'PICKUP', 'RIDING', 'LEFT'].map(every), Array(6).fill(15_000));
  assert.deepEqual(['RECHECK', 'FAILED'].map(every), [5000, 5000]);
  assert.deepEqual(['IDLE', 'LOADING', 'NONE', 'ENDED', 'UNAVAILABLE', 'INVALID'].map(every), Array(6).fill(null));
});

test('대기 한도와 제안 기한에 맞춰 다시 확인한다', () => {
  assert.equal(watchOf(at({ stage: 'SEARCHING' })).deadline, LIMIT);
  assert.equal(watchOf(at({ stage: 'PROPOSAL', expiresAt: '2026-12-28T00:05:00Z' })).deadline, '2026-12-28T00:05:00Z');
  assert.equal(watchOf(at({ stage: 'WAITING' })).deadline, null);
});

test('로그인마다 처음 한 번만 진행 중인 호출로 보낸다', () => {
  assert.deepEqual([claimFirstOpen(1), claimFirstOpen(1), claimFirstOpen(2), claimFirstOpen(2)], [true, false, true, false]);
});

test('내지 않은 요금은 확인이 끝날 때까지 다시 찾고, 그동안 새로 부른 호출로는 저절로 보내지 않는다', () => {
  assert.deepEqual([claimUnpaidLookup(3), claimUnpaidLookup(3)], [true, true]);
  assert.equal(claimFirstOpen(3), false);
  endUnpaidLookup(3);
  assert.equal(claimUnpaidLookup(3), false);
});

test('진행 중인 호출로 이미 보냈으면 내지 않은 요금을 찾지 않는다', () => {
  assert.equal(claimFirstOpen(4), true);
  assert.equal(claimUnpaidLookup(4), false);
});

test('택시 호출 메뉴는 부른 택시가 있으면 그 호출을, 먼저 내렸거나 타지 않았으면 운행 화면을, 없으면 호출 시트를 연다', () => {
  const current = (status?: string) => ({ call: { call_id: 'C1' }, my_ride: status ? { status } : null });
  assert.equal(callTabHref(null), '/ride-request');
  assert.deepEqual([undefined, 'WAITING'].map((one) => callTabHref(current(one))), Array(2).fill({ pathname: '/calls/[callId]', params: { callId: 'C1' } }));
  assert.deepEqual(['ALIGHTED', 'NO_SHOW'].map((one) => callTabHref(current(one))), Array(2).fill({ pathname: '/calls/[callId]/ride', params: { callId: 'C1' } }));
});
