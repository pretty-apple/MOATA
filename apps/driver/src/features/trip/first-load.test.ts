import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '@moata/shared/src/api.ts';
import { createFirstLoad } from './first-load.ts';
import { trip } from './fixture.ts';
import type { Trip } from './rules.ts';

const ASSIGNED = trip([['a', 'c1', 'WAITING', 2]], { state_version: 5 });
const CANCELED = trip([], { status: 'CANCELED', state_version: 6, stops: [] });
const event = (type: string, data: unknown = {}) => ({ type, data });
const canceled = event('dispatch.canceled', { trip_id: 't1' });
const AUTH = event('auth.ok', { connection_id: 'conn_1' });
const settle = () => new Promise((resolve) => setTimeout(resolve));

function setup() {
  const reads: { done: (next: Trip) => Promise<unknown>; lose: () => Promise<unknown> }[] = [];
  const world = { shown: [] as string[], error: '', refreshed: 0, active: true };
  const first = createFirstLoad({
    tripId: 't1',
    read: () => new Promise((resolve, reject) => {
      reads.push({ done: (next) => (resolve(next), settle()), lose: () => (reject(new ApiError(0, 'NETWORK', '끊김')), settle()) });
    }),
    show: (next) => void world.shown.push(next.status),
    fail: (message) => void (world.error = message),
    refresh: () => void world.refreshed++,
    need: () => true,
  });
  const send = (...events: { type: string; data: unknown }[]) => events.forEach((one) => first.onEvent(one, world.active, null));
  return { reads, world, first, send };
}

test('첫 조회가 끝나기 전에 취소되면 취소된 운행만 화면에 넣는다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  send(canceled);
  await reads[0].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown], [2, []]);
  await reads[1].done(CANCELED);
  assert.deepEqual([reads.length, world.shown], [2, ['CANCELED']]);
});

test('화면을 처음 열고 이벤트가 없으면 한 번만 조회한다', async () => {
  const { reads, world, first } = setup();
  first.resume();
  await reads[0].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown, world.refreshed], [1, ['ASSIGNED'], 0]);
});

test('다른 운행이나 운행과 상관없는 이벤트로는 다시 조회하지 않는다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  send(event('dispatch.canceled', { trip_id: 't2' }), event('boarding.updated', { trip_id: 't2', call_id: 'c1' }), event('notification', null), event('notification'));
  await reads[0].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown], [1, ['ASSIGNED']]);
});

test('호출 ID만 있는 이벤트가 오면 다시 조회한다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  send(event('boarding.updated', { call_id: 'c9' }));
  await reads[0].done(ASSIGNED);
  await reads[1].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown], [2, ['ASSIGNED']]);
});

test('여러 이벤트가 한꺼번에 와도 다시 조회는 한 번만 한다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  send(canceled, AUTH, event('boarding.updated', { call_id: 'c1' }), canceled);
  first.resume();
  await reads[0].done(ASSIGNED);
  await reads[1].done(CANCELED);
  assert.deepEqual([reads.length, world.shown], [2, ['CANCELED']]);
});

test('다시 읽는 중에 온 이벤트도 놓치지 않는다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  send(event('driver.arrived', { trip_id: 't1' }));
  await reads[0].done(ASSIGNED);
  send(canceled);
  await reads[1].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown], [3, []]);
  await reads[2].done(CANCELED);
  assert.deepEqual([reads.length, world.shown], [3, ['CANCELED']]);
});

test('답이 온 순간에 겹친 이벤트도 놓치지 않는다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  const done = reads[0].done(ASSIGNED);
  send(canceled);
  await done;
  await reads[1].done(CANCELED);
  assert.deepEqual(world.shown, ['CANCELED']);
});

test('조회가 끝난 직후 화면에 반영되기 전에 온 이벤트도 다시 조회한다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  await reads[0].done(ASSIGNED);
  send(canceled);
  assert.equal(world.refreshed, 1);
  send(event('boarding.updated', { call_id: 'c9' }), event('dispatch.canceled', { trip_id: 't2' }));
  assert.equal(world.refreshed, 1);
  assert.equal(reads.length, 1);
});

test('첫 조회 중에 다시 연결돼도 다시 읽는다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  send(AUTH);
  await reads[0].done(ASSIGNED);
  await reads[1].done(CANCELED);
  assert.deepEqual([reads.length, world.shown], [2, ['CANCELED']]);
});

test('화면이 뒤에 있을 때 온 취소도 돌아온 뒤 반영된다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  world.active = false;
  send(canceled);
  await reads[0].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown], [2, []]);
  world.active = true;
  first.resume();
  await reads[1].done(CANCELED);
  await reads[2].done(CANCELED);
  assert.deepEqual([reads.length, world.shown], [3, ['CANCELED']]);
});

test('첫 조회 중에 화면으로 돌아오면 받은 이벤트가 없어도 다시 읽는다', async () => {
  const { reads, world, first } = setup();
  first.resume();
  first.resume();
  await reads[0].done(ASSIGNED);
  await reads[1].done(CANCELED);
  assert.deepEqual([reads.length, world.shown], [2, ['CANCELED']]);
});

test('다시 읽기가 실패하면 옛 내용을 보이지 않고, 다시 시도하면 새로 읽는다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  send(canceled);
  await reads[0].done(ASSIGNED);
  await reads[1].lose();
  assert.deepEqual([reads.length, world.shown, world.error], [2, [], '끊김']);
  void first.load();
  assert.equal(world.error, '');
  await reads[2].done(CANCELED);
  assert.deepEqual([reads.length, world.shown], [3, ['CANCELED']]);
});

test('첫 조회가 실패해도 그사이 기억한 것이 있으면 다시 읽는다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  send(AUTH);
  await reads[0].lose();
  assert.equal(world.error, '');
  await reads[1].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown], [2, ['ASSIGNED']]);
});

test('조회 중이 아닐 때 다시 연결되거나 화면으로 돌아오면 바로 조회한다', async () => {
  const { reads, world, first, send } = setup();
  first.resume();
  await reads[0].lose();
  world.active = false;
  send(AUTH);
  assert.equal(reads.length, 1);
  world.active = true;
  send(AUTH);
  assert.equal(reads.length, 2);
  await reads[1].lose();
  first.resume();
  await reads[2].done(ASSIGNED);
  first.resume();
  assert.deepEqual([reads.length, world.shown, world.refreshed], [3, ['ASSIGNED'], 1]);
});

test('첫 조회 중에 다시 읽으라고 하면 앞의 응답은 버리고 한 번 더 읽는다', async () => {
  const { reads, world, first } = setup();
  first.resume();
  first.resume();
  await reads[0].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown], [2, []]);
  await reads[1].done(ASSIGNED);
  assert.deepEqual([reads.length, world.shown], [2, ['ASSIGNED']]);
});
