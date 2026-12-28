import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createSequence, isStateEvent } from './sequence.ts';

const event = (event_id: string, state_version: number | null, scope_id = 'C-1') => ({ event_id, type: 'x', occurred_at: '2026-12-24T13:04:20Z', scope: 'CALL', scope_id, state_version, data: {} });

test('같은 이벤트와 지난 버전은 버린다', () => {
  const sequence = createSequence();
  assert.deepEqual([['a', 7], ['a', 7], ['b', 6], ['c', 9]].map(([id, version]) => sequence.isNew(event(id as string, version as number))), [true, false, false, true]);
});

test('조회한 버전 이하는 버린다', () => {
  const sequence = createSequence();
  sequence.read('CALL', 'C-1', 9);
  assert.equal(sequence.isNew(event('a', 9)), false);
  assert.equal(sequence.isNew(event('b', 10)), true);
  sequence.read('CALL', 'C-1', 3);
  assert.equal(sequence.isNew(event('c', 4)), false);
});

test('다른 호출의 버전과 섞지 않는다', () => {
  const sequence = createSequence();
  sequence.read('CALL', 'C-1', 9);
  assert.equal(sequence.isNew(event('a', 1, 'C-2')), true);
});

test('버전이 없으면 ID로만 거르고, 최근 200개까지 기억한다', () => {
  const sequence = createSequence();
  assert.equal(sequence.isNew(event('a', null)), true);
  assert.equal(sequence.isNew(event('a', null)), false);
  for (let i = 0; i < 200; i++) sequence.isNew(event(`n${i}`, null));
  assert.equal(sequence.isNew(event('a', null)), true);
  assert.equal(sequence.isNew({ type: 'auth.ok', data: {} }), true);
});

test('지금까지 본 가장 새로운 버전을 알려 준다', () => {
  const sequence = createSequence();
  assert.equal(sequence.latest('CALL', 'C-1'), 0);
  sequence.read('CALL', 'C-1', 7);
  sequence.isNew(event('a', 9));
  assert.equal(sequence.latest('CALL', 'C-1'), 9);
  assert.equal(sequence.latest('CALL', 'C-2'), 0);
});

test('필드가 온전한 상태 이벤트만 믿고, 아닌 것은 버전을 바꾸지 못한다', () => {
  assert.equal(isStateEvent(event('a', 8)), true);
  for (const change of [{ event_id: undefined }, { event_id: 7 }, { state_version: 'bad' }, { state_version: 8.5 }, { data: null }, { data: 'x' }, { occurred_at: undefined }, { occurred_at: '언젠가' }, { scope_id: 1 }]) {
    const sequence = createSequence();
    const broken = { ...event('a', 8), ...change } as never;
    assert.equal(isStateEvent(broken), false, JSON.stringify(change));
    sequence.isNew(broken);
    assert.equal(sequence.latest('CALL', 'C-1'), 0);
    assert.equal(sequence.isNew(event('a', 8)), true, JSON.stringify(change));
  }
});

test('0도 유효한 버전이라 처음 온 것은 새 이벤트고, 0을 조회한 뒤에는 지난 것이다', () => {
  const sequence = createSequence();
  assert.equal(sequence.isNew(event('a', 0)), true);
  assert.equal(sequence.isNew(event('b', 0)), false);
  sequence.read('CALL', 'C-2', 0);
  assert.equal(sequence.isNew(event('c', 0, 'C-2')), false);
});

test('모양이 틀린 이벤트는 조회만 하게 하고, 버전과 ID를 기억하지 않는다', () => {
  for (const wrong of [{ data: [] }, { state_version: -1 }, { state_version: 1.5 }]) {
    const sequence = createSequence();
    sequence.read('CALL', 'C-1', 1);
    const bad = { ...event('E1', 91), ...wrong };
    assert.equal(isStateEvent(bad), false);
    assert.equal(sequence.isNew(bad), true);
    assert.equal(sequence.latest('CALL', 'C-1'), 1);
    assert.equal(sequence.isNew(event('E1', 2)), true);
    assert.equal(sequence.isNew(event('E3', 3)), true);
  }
});
