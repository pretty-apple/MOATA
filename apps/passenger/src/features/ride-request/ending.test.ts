import assert from 'node:assert/strict';
import { test } from 'node:test';

import { endingOf, isClosing } from './ending.ts';

test('배차에 실패하면 서버가 준 이유에 맞게 알리고 다시 부를 수 있다', () => {
  const expired = endingOf('UNMATCHED', 'WAIT_EXPIRED');
  const broken = endingOf('UNMATCHED', 'VEHICLE_BREAKDOWN');
  const canceled = endingOf('UNMATCHED', 'DRIVER_CANCELED');
  assert.match(expired.note, /기다리는 시간 안에/);
  assert.match(broken.note, /고장/);
  assert.match(canceled.note, /기사님이 취소/);
  for (const reason of [null, 'NO_ROUTE']) {
    const { title, note } = endingOf('UNMATCHED', reason);
    assert.equal(title, '택시를 찾지 못했어요');
    assert.doesNotMatch(note, /NO_ROUTE|승차장/, '모르는 이유를 지어내거나 그대로 보이지 않는다');
  }
  for (const one of [expired, broken, canceled]) assert.equal(one.canCallAgain, true);
});

test('취소한 호출은 다시 부를 수 있고, 이용했거나 타지 않은 호출은 실패로 알리지 않는다', () => {
  assert.deepEqual([endingOf('CANCELED', 'ETC').title, endingOf('CANCELED', 'ETC').canCallAgain], ['취소한 호출이에요', true]);
  for (const status of ['COMPLETED', 'NO_SHOW', 'NEW_STATUS']) {
    const { title, canCallAgain } = endingOf(status, null);
    assert.doesNotMatch(title, /찾지 못/, status);
    assert.equal(canCallAgain, false, status);
  }
});

test('기다리는 시간이 끝났어도 서버가 호출을 닫기 전이면 끝났다고 하지 않는다', () => {
  assert.equal(isClosing({ dispatch_status: 'ENDED', call_status: 'REQUESTED' }), true);
  for (const call_status of ['UNMATCHED', 'CANCELED', 'COMPLETED']) assert.equal(isClosing({ dispatch_status: 'ENDED', call_status }), false);
  assert.equal(isClosing({ dispatch_status: 'SEARCHING', call_status: 'REQUESTED' }), false);
});
