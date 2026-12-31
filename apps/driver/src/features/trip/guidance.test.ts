import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';

import type { Maneuver, Position } from '../navigation/guide.ts';
import { createRerouter } from '../navigation/reroute.ts';
import { secondsTo, guidanceReducer, guideTo, needsRoute, routeLine, type Directions, type Guidance, type GuidanceAction } from './guidance.ts';

const METERS = 111_195;
const at = (east: number) => ({ lat: 37.5, lng: 127 + east / (METERS * Math.cos((37.5 * Math.PI) / 180)) });
const arrive = (along: number, id: string): Maneuver => ({ type: 'arrive', modifier: null, name: '', ...at(along), along_meters: along, point_id: id });
const route = (...ids: string[]): Directions => ({
  status: 'OK', polyline: [at(0), at(1000 * ids.length)], maneuvers: ids.map((id, i) => arrive(1000 * (i + 1), id)),
  legs: ids.map((to) => ({ to, distance_meters: 1000, duration_seconds: 100 })),
});
const here = (east: number): Position => ({ ...at(east), accuracy: 5, heading: null, time: 1000 });
const run = (...actions: GuidanceAction[]) => actions.reduce<Guidance | null>(guidanceReducer, null);
const load = (ids: string[], goal: string, east = 0): GuidanceAction => ({ type: 'route', route: route(...ids), goal, places: {}, position: here(east) });

test('다음 목적지가 지금 경로의 다음 구간이면 경로를 이어 쓴다', () => {
  const first = run(load(['s1', 's2', 's3'], 's1'));
  const next = guidanceReducer(first, { type: 'goal', goal: 's2' });
  assert.equal(!guideTo(next, 's2'), false);
  assert.equal(next!.route, first!.route);
  assert.equal(next!.guide.legIndex, 1);
  assert.equal(next!.guide.along, 1000);
});

test('목적지가 그대로면 안내 구간도 그대로다', () => {
  const now = run(load(['s2', 's3'], 's2'), { type: 'move', position: here(200), now: 1000 });
  const same = guidanceReducer(now, { type: 'goal', goal: 's2' });
  assert.equal(Math.round(now!.guide.along), 200);
  assert.equal(same, now);
  assert.equal(same!.guide.legIndex, 0);
});

test('다음 구간과 다르면 새로 받는다', () => {
  const now = run(load(['s1', 's2', 's3'], 's1'), { type: 'goal', goal: 's3' });
  assert.equal(!guideTo(now, 's3'), true);
  const loaded = guidanceReducer(now, load(['s3'], 's3', 300));
  assert.equal(!guideTo(loaded, 's3'), false);
  assert.ok(Math.abs(loaded!.guide.along - 300) < 1);
});

test('경로가 없으면 받고, 안내할 곳이 없으면 받지 않는다', () => {
  assert.equal(needsRoute(null, ['s1']), true);
  assert.equal(needsRoute(null, []), false);
  assert.equal(guidanceReducer(null, { type: 'move', position: here(0), now: 1000 }), null);
});

test('응답이 온 사이 목적지가 다음 곳으로 바뀌었으면 그 구간부터 안내한다', () => {
  const now = run(load(['s2', 's3'], 's3'));
  assert.equal(now!.guide.legIndex, 1);
  assert.equal(!guideTo(now, 's3'), false);
});

test('길을 다시 찾는 중에 다음 구간으로 가면 늦게 온 옛 경로를 쓰지 않는다', () => {
  let now = run(load(['s2', 's3'], 's2'));
  now = { ...now!, searching: true, searches: 1 };
  now = guidanceReducer(now, { type: 'goal', goal: 's3' });
  assert.equal(guidanceReducer(now, { type: 'reroute', route: route('s2', 's3'), id: 1, now: 2000 }), now);
});

test('승차장까지는 그 구간만, 출발한 뒤에는 남은 구간을 모두 그린다', () => {
  const now = run(load(['s1', 's2', 's3'], 's1'))!;
  const length = (line: { lng: number }[]) => Math.round((line.at(-1)!.lng - line[0].lng) * METERS * Math.cos((37.5 * Math.PI) / 180));
  assert.equal(length(routeLine(now, true)), 1000);
  assert.equal(length(routeLine(guidanceReducer(now, { type: 'goal', goal: 's2' })!, false)), 2000);
  const moved = [100, 200, 300, 400].reduce<Guidance | null>((state, east) => guidanceReducer(state, { type: 'move', position: { ...here(east), time: east * 100 }, now: east * 100 }), now)!;
  assert.equal(length(routeLine(moved, true)), 600); // 지나온 길은 빠진다
});

test('길 안내를 시작하기 전에 나온 말은 버리고 다시 안내한다', () => {
  const now = run(load(['s2'], 's2', 950), { type: 'move', position: here(975), now: 1000 })!;
  assert.ok(now.say && now.guide.announced.length);
  const begun = guidanceReducer(now, { type: 'begin' })!;
  assert.deepEqual([begun.say, begun.guide.announced, begun.guide.along], [null, [], now.guide.along]);
});

test('남은 시간은 그 하차지까지의 구간을 더한다', () => {
  const now = run(load(['s2', 's3'], 's2'), { type: 'move', position: here(200), now: 1000 })!;
  assert.equal(Math.round(secondsTo(now, 's2')!), 80);
  assert.equal(Math.round(secondsTo(now, 's3')!), 180);
  assert.equal(secondsTo(now, 's9'), null);
  assert.equal(secondsTo(null, 's2'), null);
});

test('하차지를 모르면 남은 시간도 모른다', () => {
  assert.equal(secondsTo(run(load(['s2'], 's2')), undefined), null);
});

test('목적지가 바뀌어 새 경로를 기다리는 동안에는 이전 경로로 안내하지 않는다', () => {
  const now = run(load(['s2', 's3', 's4'], 's2', 950), { type: 'move', position: here(975), now: 1000 })!;
  assert.ok(now.say);
  assert.equal(guideTo(now, 's2')!.say, now.say);
  assert.equal(guideTo(now, 's4'), null);
  const moved = guidanceReducer(now, { type: 'move', position: here(990), now: 2000 });
  assert.equal(guideTo(moved, 's4'), null);
  assert.equal(guideTo(guidanceReducer(moved, load(['s4'], 's4')), 's4')!.say, null);
});

test('뒤 목적지가 사라지거나 늘면 지금 안내는 이어 가면서 경로를 새로 받는다', () => {
  const now = run(load(['s2', 's3', 's4'], 's2'));
  assert.equal(needsRoute(now, ['s2', 's3', 's4']), false);
  for (const goals of [['s2', 's4'], ['s2', 's3'], ['s2', 's3', 's5', 's4']]) {
    assert.equal(needsRoute(now, goals), true);
    assert.equal(guideTo(now, 's2'), now);
  }
  const fresh = guidanceReducer(now, load(['s2', 's4'], 's2'));
  assert.equal(needsRoute(fresh, ['s2', 's4']), false);
  assert.deepEqual(fresh!.route.legs.map((leg) => leg.to), ['s2', 's4']);
  assert.equal(needsRoute(guideTo(fresh, 's4'), ['s4']), false);
});

function drive(t: TestContext, first: GuidanceAction) {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 1_000_000 });
  const sent: ((route: Directions) => void)[] = [];
  let state = run(first)!;
  let goal = 's2';
  let moves = 0;
  const sync = () => {
    const guided = guideTo(state, goal, moves);
    if (guided) rerouter.update(guided);
    else rerouter.stop();
  };
  const dispatch = (action: GuidanceAction) => {
    state = guidanceReducer(state, action)!;
    queueMicrotask(sync);
  };
  const rerouter = createRerouter<Directions>({ request: () => new Promise((ok) => sent.push(ok)), dispatch });
  const settle = async () => { for (let i = 0; i < 20; i++) await null; };
  return {
    sent,
    get state() { return state; },
    act: async (action: GuidanceAction) => { dispatch(action); await settle(); },
    aim: async (next: string) => { goal = next; dispatch({ type: 'goal', goal }); await settle(); },
    move: async (count: number) => { moves = count; sync(); await settle(); },
    ok: async (i: number, next: Directions) => { sent[i](next); await settle(); },
    lose: async () => {
      for (let i = 0; i < 7; i++) {
        t.mock.timers.tick(1000);
        dispatch({ type: 'move', position: { ...here(100), lat: 37.51, time: Date.now() }, now: Date.now() });
        await settle();
      }
    },
  };
}

test('다시 찾은 뒤 목적지가 바뀌어 새 경로를 받아도 또 벗어나면 다시 찾는다', async (t) => {
  const app = drive(t, load(['s2', 's3', 's4'], 's2'));
  await app.lose();
  assert.equal(app.sent.length, 1);
  await app.ok(0, route('s2', 's3', 's4'));
  await app.aim('s4');
  await app.act(load(['s4'], 's4'));
  await app.lose();
  assert.equal(app.sent.length, 2);
  const found = route('s4');
  await app.ok(1, found);
  assert.deepEqual([app.state.route, app.state.searching], [found, false]);
});

test('목적지가 바뀌기 전에 보낸 재탐색 응답은 언제 와도 쓰지 않는다', async (t) => {
  for (const late of ['새 경로를 기다릴 때', '새 경로를 받은 뒤', '다시 벗어난 뒤']) {
    const app = drive(t, load(['s2', 's3', 's4'], 's2'));
    await app.lose();
    assert.equal(app.sent.length, 1);
    await app.aim('s4');
    if (late !== '새 경로를 기다릴 때') await app.act(load(['s4'], 's4'));
    if (late === '다시 벗어난 뒤') await app.lose();
    const before = app.state.route;
    await app.ok(0, route('s2', 's4'));
    assert.equal(app.state.route, before, late);
    if (late === '다시 벗어난 뒤') assert.equal(app.sent.length, 2);
    t.mock.timers.reset();
  }
});

const loadAs = (moves: number, ids: string[], goal: string, east = 0) => ({ ...load(ids, goal, east), moves }) as GuidanceAction;

test('정차 ID가 같아도 목적지가 바뀌면 새 경로가 올 때까지 옛 경로로 안내하거나 도착으로 판정하지 않는다', () => {
  const arrived = run(load(['s2'], 's2', 950), { type: 'move', position: here(990), now: 1000 })!;
  assert.ok(guideTo(arrived, 's2', 0)!.say);
  assert.equal(guideTo(arrived, 's2', 1), null);
  assert.equal(needsRoute(guideTo(arrived, 's2', 1), ['s2']), true);
  const fresh = guidanceReducer(arrived, loadAs(1, ['s2'], 's2'));
  assert.deepEqual([guideTo(fresh, 's2', 1)!.say, needsRoute(guideTo(fresh, 's2', 1), ['s2'])], [null, false]);
});

test('A, B, A로 돌아와도 앞의 A 경로는 쓰지 않고, 늦게 온 A 응답이 새 경로를 덮지 않는다', () => {
  const first = run(loadAs(0, ['s2'], 's2'));
  assert.equal(guideTo(first, 's2', 2), null);
  assert.equal(guideTo(guidanceReducer(first, loadAs(0, ['s2'], 's2', 100)), 's2', 2), null);
  assert.equal(guideTo(guidanceReducer(first, loadAs(1, ['s2'], 's2', 100)), 's2', 2), null);
  const fresh = guidanceReducer(first, loadAs(2, ['s2'], 's2', 200));
  for (const late of [0, 1]) assert.equal(guidanceReducer(fresh, loadAs(late, ['s2'], 's2', 500)), fresh);
});

test('A, B, A로 바뀐 뒤 옛 재탐색 응답은 언제 와도 쓰지 않고, 재탐색 번호는 계속 늘어난다', async (t) => {
  for (const late of ['새 경로를 기다릴 때', '새 경로를 받은 뒤', '다시 벗어난 뒤']) {
    const app = drive(t, load(['s2'], 's2'));
    await app.lose();
    assert.deepEqual([app.sent.length, app.state.searches], [1, 1]);
    await app.move(1);
    await app.move(2);
    if (late !== '새 경로를 기다릴 때') await app.act(loadAs(2, ['s2'], 's2'));
    if (late === '다시 벗어난 뒤') {
      await app.lose();
      assert.equal(app.state.searches, 2);
    }
    const before = app.state.route;
    await app.ok(0, route('s2'));
    assert.equal(app.state.route, before, late);
    if (late === '다시 벗어난 뒤') {
      const found = route('s2');
      await app.ok(1, found);
      assert.equal(app.state.route, found);
      assert.ok(guideTo(app.state, 's2', 2));
    }
    t.mock.timers.reset();
  }
});

test('확인하는 사이 A로 돌아와 목적지가 그대로여도, 그 전에 보낸 재탐색 응답은 쓰지 않고 새로 찾는다', async (t) => {
  const app = drive(t, load(['s2'], 's2'));
  await app.lose();
  assert.equal(app.sent.length, 1);
  await app.act({ type: 'pause' });
  const before = app.state.route;
  await app.ok(0, route('s2'));
  assert.equal(app.state.route, before);
  await app.lose();
  assert.deepEqual([app.sent.length, app.state.searches], [2, 2]);
  const found = route('s2');
  await app.ok(1, found);
  assert.equal(app.state.route, found);
});

test('확인하는 동안에는 하던 안내를 지우고 위치만 이어 간다', () => {
  const now = run(load(['s2'], 's2', 950), { type: 'move', position: here(975), now: 1000 }, { type: 'pause' })!;
  assert.deepEqual([now.say, now.guide.announced, Math.round(now.guide.along)], [null, [], 975]);
});
