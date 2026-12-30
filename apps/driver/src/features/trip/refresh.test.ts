import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';

import { ApiError } from '@moata/shared/src/api.ts';
import { createFirstLoad } from './first-load.ts';
import { riding } from './fixture.ts';
import { createRefresh } from './refresh.ts';
import { follow, isOutdated, type Trip } from './rules.ts';

const at = (state_version: number, more: Partial<Trip> = {}): Trip => ({ ...riding(['a', 'c1', 'BOARDED', 2]), state_version, ...more });
const changed = (state_version: number, trip_id = 't1') => ({ type: 'trip.destination_changed', scope: 'SHIFT', state_version, data: { trip_id } });
const AUTH = { type: 'auth.ok', data: {} };

async function setup(t: TestContext) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const settle = async () => { for (let i = 0; i < 30; i++) await null; };
  const reads: { done: (next: Trip) => Promise<void>; lose: () => Promise<void> }[] = [];
  const world = { trip: null as Trip | null, needed: 0, active: true, open: 0, most: 0 };
  const read = () => new Promise<Trip>((resolve, reject) => {
    world.most = Math.max(world.most, ++world.open);
    reads.push({
      done: (next) => (world.open--, resolve(next), settle()),
      lose: () => (world.open--, reject(new ApiError(0, 'NETWORK', '끊김')), settle()),
    });
  });
  const refresh = createRefresh({ read, show: (next) => void (world.trip = follow(world.trip, next)), wait: (version) => void (world.needed = version) });
  const first = createFirstLoad({ tripId: 't1', read, show: refresh.keep, fail: () => {}, refresh: refresh.run, need: refresh.need });
  const go = async (active: boolean) => {
    world.active = active;
    if (active) { refresh.resume(); first.resume(); } else refresh.pause();
    await settle();
  };
  await go(true);
  await reads[0].done(at(5));
  return {
    reads, world, go, refresh, first,
    send: async (event: Parameters<typeof first.onEvent>[0]) => { first.onEvent(event, world.active, world.trip); await settle(); },
    pass: async (ms: number) => { t.mock.timers.tick(ms); await settle(); },
    outdated: () => isOutdated(world.trip!, world.needed),
  };
}

test('변경 이벤트를 받으면 필요한 버전을 읽을 때까지 안내를 멈춘다', async (t) => {
  const app = await setup(t);
  assert.equal(app.outdated(), false);
  await app.send(changed(7));
  assert.deepEqual([app.reads.length, app.outdated()], [2, true]);
  await app.reads[1].done(at(7));
  assert.equal(app.outdated(), false);
  await app.pass(60_000);
  assert.equal(app.reads.length, 2);
});

test('필요한 버전보다 오래된 응답은 재시도를 끝내지 않는다', async (t) => {
  const app = await setup(t);
  await app.send(changed(7));
  await app.reads[1].done(at(6));
  assert.equal(app.outdated(), true);
  await app.pass(4999);
  assert.equal(app.reads.length, 2);
  await app.pass(1);
  assert.equal(app.reads.length, 3);
  await app.reads[2].lose();
  await app.pass(5000);
  await app.reads[3].done(at(7));
  assert.equal(app.outdated(), false);
  await app.pass(60_000);
  assert.equal(app.reads.length, 4);
});

test('이미 읽은 버전이나 다른 운행의 이벤트는 무시한다', async (t) => {
  const app = await setup(t);
  for (const event of [changed(5), changed(4), changed(9, 't2')]) await app.send(event);
  assert.deepEqual([app.reads.length, app.outdated()], [1, false]);
});

test('앱이 뒤에 있을 때 받은 변경은 돌아와서 조회하고, 실패해도 5초 뒤 이어 간다', async (t) => {
  const app = await setup(t);
  await app.go(false);
  await app.send(changed(7));
  await app.pass(60_000);
  assert.deepEqual([app.reads.length, app.outdated()], [1, true]);
  await app.go(true);
  await app.reads[1].lose();
  assert.equal(app.outdated(), true);
  await app.pass(5000);
  await app.reads[2].done(at(7));
  assert.deepEqual([app.reads.length, app.outdated()], [3, false]);
});

test('이벤트를 못 받은 채 돌아오거나 다시 연결된 뒤 조회가 실패하면 5초 뒤 이어 가고 안내는 멈추지 않는다', async (t) => {
  for (const by of ['복귀', '재연결']) {
    const app = await setup(t);
    if (by === '복귀') { await app.go(false); await app.go(true); } else await app.send(AUTH);
    await app.reads[1].lose();
    assert.equal(app.outdated(), false, by);
    await app.pass(5000);
    await app.reads[2].done(at(8));
    await app.pass(60_000);
    assert.deepEqual([app.reads.length, app.world.trip!.state_version], [3, 8], by);
    t.mock.timers.reset();
  }
});

test('운행이 끝나거나 화면을 벗어나면 다시 조회하지 않는다', async (t) => {
  for (const status of ['COMPLETED', 'CANCELED', 'INTERRUPTED'] as const) {
    const app = await setup(t);
    await app.send(changed(9));
    await app.reads[1].done(at(8, { status }));
    await app.pass(60_000);
    assert.deepEqual([app.reads.length, app.outdated()], [2, false], status);
    t.mock.timers.reset();
  }
  const app = await setup(t);
  await app.send(changed(9));
  await app.reads[1].lose();
  await app.go(false);
  await app.pass(60_000);
  assert.equal(app.reads.length, 2);
  await app.go(true);
  await app.go(false);
  await app.reads[2].lose();
  await app.pass(60_000);
  assert.equal(app.reads.length, 3);
});

test('여러 이벤트와 저장 뒤 조회가 겹쳐도 한 번에 하나만 조회하고, 조회 중에 온 변경은 놓치지 않는다', async (t) => {
  const app = await setup(t);
  await app.send(changed(6));
  await app.send(changed(7));
  await app.send(changed(8));
  const saved = app.refresh.load();
  assert.equal(app.reads.length, 2);
  await app.reads[1].done(at(6));
  await app.reads[2].done(at(8));
  assert.equal((await saved).state_version, 8);
  while (app.world.open) await app.reads.at(-1)!.done(at(8));
  await app.pass(60_000);
  assert.deepEqual([app.world.most, app.outdated()], [1, false]);
  assert.ok(app.reads.length <= 4);
});

test('저장 뒤 조회가 필요한 버전을 읽으면 기다리던 재시도를 멈춘다', async (t) => {
  const app = await setup(t);
  await app.send(changed(7));
  await app.reads[1].lose();
  const saved = app.refresh.load();
  await Promise.resolve();
  await app.reads[2].done(at(7));
  await saved;
  await app.pass(60_000);
  assert.equal(app.reads.length, 3);
});

test('첫 조회 중에 온 변경보다 오래된 첫 응답도 다시 조회한다', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const versions = [5, 6, 7];
  const shown: number[] = [];
  const read = async () => at(versions.shift()!);
  const refresh = createRefresh({ read, show: (next) => void shown.push(next.state_version), wait: () => {} });
  const first = createFirstLoad({ tripId: 't1', read, show: refresh.keep, fail: () => {}, refresh: refresh.run, need: refresh.need });
  refresh.resume();
  first.resume();
  first.onEvent(changed(7), true, null);
  for (let i = 0; i < 30; i++) await null;
  assert.deepEqual(shown, [6]);
  t.mock.timers.tick(5000);
  for (let i = 0; i < 30; i++) await null;
  assert.deepEqual(shown, [6, 7]);
});

test('승차장이 바뀌었다는 이벤트를 받으면 새 승차장을 읽을 때까지 안내를 멈춘다', async (t) => {
  const app = await setup(t);
  await app.go(false);
  await app.send({ ...changed(6), type: 'pickup.changed' });
  assert.equal(app.outdated(), true);
  await app.go(true);
  assert.equal(app.outdated(), true);
  await app.reads[1].done(at(6));
  assert.equal(app.outdated(), false);
});

test('배정 조회로 승차장이 바뀐 것을 알면 새로 읽을 때까지 안내를 멈춘다', async (t) => {
  const app = await setup(t);
  app.first.reread(5);
  assert.deepEqual([app.reads.length, app.outdated()], [1, false]);
  app.first.reread(6);
  await app.pass(0);
  await app.reads[1].lose();
  assert.equal(app.outdated(), true);
  await app.pass(5000);
  await app.reads[2].done(at(6));
  assert.equal(app.outdated(), false);
});
