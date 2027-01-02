import assert from 'node:assert/strict';
import { test } from 'node:test';

import { pathOf, pendingPath, setPendingPath, stageOf } from './entry.ts';

test('알림의 대상에 맞는 진입 경로를 연다', () => {
  assert.equal(pathOf({ type: 'INVITATION', id: 'inv_4' }), '/invitations/inv_4');
  assert.equal(pathOf({ type: 'CALL', id: 'call_1' }), '/calls/call_1');
  assert.equal(pathOf({ type: 'CALL', id: '../me' }), '/calls/..%2Fme');
  assert.equal(pathOf({ type: 'TRIP', id: 'trip_1' }), '/me/trips/trip_1');
  assert.equal(pathOf({ type: 'CASE', id: 'case_1' }), '/me/support/case_1');
  assert.equal(pathOf({ type: 'SANCTION', id: 'san_1' }), '/me/restrictions');
  assert.equal(pathOf({ type: 'APPEAL', id: 'apl_1' }), '/me/restrictions');
  assert.equal(pathOf({ type: 'UNKNOWN', id: 'x_1' }), null);
  assert.equal(pathOf({ type: 'CALL', id: null }), null);
  assert.equal(pathOf(null), null);
});

test('배차 상태에 맞는 화면을 고른다', () => {
  assert.equal(stageOf('SEARCHING'), 'MATCHING');
  assert.equal(stageOf('WAITING_REPRESENTATIVES'), 'PROPOSAL');
  assert.equal(stageOf('WAITING_DRIVER'), 'MATCHING');
  assert.equal(stageOf('CONFIRMING'), 'MATCHING');
  assert.equal(stageOf('ASSIGNED'), 'PICKUP');
  assert.equal(stageOf('ENDED'), 'ENDED');
});

test('로그인 뒤에 열 경로를 지울 때까지 기억한다', () => {
  setPendingPath('/invitations/inv_4');
  assert.equal(pendingPath(), '/invitations/inv_4');
  assert.equal(pendingPath(), '/invitations/inv_4');
  setPendingPath(null);
  assert.equal(pendingPath(), null);
});
