import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from './api.ts';
import { createSynced } from './synced.ts';

function setup() {
  const waiting: { done: (value: string) => void; fail: (e: Error) => void }[] = [];
  const store = createSynced({ value: '', error: '' }, () => new Promise<string>((done, fail) => waiting.push({ done, fail })), (value) => store.set({ value }));
  store.open();
  return { store, waiting };
}

test('뒤에 시작한 조회가 있으면 앞선 조회는 상태에도 판단에도 쓰지 않는다', async () => {
  const { store, waiting } = setup();
  const old = store.sync();
  const next = store.sync();
  waiting[1].done('새것');
  assert.equal(await next, '새것');
  waiting[0].done('옛것');
  await assert.rejects(old, (e: ApiError) => e.code === 'SUPERSEDED' && e.status === 0);
  assert.equal(store.get().value, '새것');
});

test('보조 조회는 진행 중인 조회와 겹치지 않고, 앞선 조회를 버리게 하지도 않는다', async () => {
  const { store, waiting } = setup();
  void store.load();
  void store.refresh();
  assert.equal(waiting.length, 1);
  waiting[0].done('값');
  await store.settled();
  assert.equal(store.get().value, '값');
  void store.refresh();
  assert.equal(waiting.length, 2);
});

test('닫힌 뒤에는 조회하지 않고 늦은 결과와 오류도 버린다', async () => {
  const { store, waiting } = setup();
  const slow = store.load();
  store.close();
  waiting[0].fail(new ApiError(503, 'X', '실패'));
  await slow;
  await store.refresh();
  assert.equal(waiting.length, 1);
  assert.deepEqual(store.get(), { value: '', error: '' });
});

test('기다리는 사이 새 조회가 시작되면 그것까지 끝나야 정리된 것이다', async () => {
  const { store, waiting } = setup();
  void store.load();
  let isSettled = false;
  const settled = store.settled().then(() => (isSettled = true));
  void store.load();
  waiting[0].done('옛것');
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(isSettled, false);
  waiting[1].done('새것');
  await settled;
  assert.equal(store.get().value, '새것');
});
