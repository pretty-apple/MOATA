import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';

import type { Maneuver, Position, Route } from './guide.ts';
import { createRerouter } from './reroute.ts';
import { routeBody, startTrip, tripReducer, type TripAction, type TripState } from './trip.ts';

const METERS = 111_195;
const SEARCHING = '경로를 다시 찾고 있어요';
const at = (east: number, north = 0) =>
  ({ lat: 37.5 + north / METERS, lng: 127 + east / (METERS * Math.cos((37.5 * Math.PI) / 180)) });
const arrive = (along: number): Maneuver =>
  ({ type: 'arrive', modifier: null, name: '', ...at(along), along_meters: along, point_id: `p${along}` });
const turn = (along: number): Maneuver => ({ ...arrive(along), type: 'turn', modifier: 'left', point_id: null });
const first: Route = { polyline: [at(0), at(4000)], maneuvers: [turn(400), arrive(1000), arrive(2000), arrive(3000), arrive(4000)] };
const fresh = (stage: number, north = 60): Route =>
  ({ polyline: [at(100, north), at(4100, north)], maneuvers: [1000, 2000, 3000, 4000].slice(stage).map((m) => arrive(m)) });

type Sent = { state: TripState; at: number; ok: (route: Route) => void; fail: () => void };

function setup(t: TestContext, route = first, gps = true) {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 1_000_000 });
  const sent: Sent[] = [];
  const said: string[] = [];
  let state = tripReducer(startTrip(route), { type: 'restart', gps });
  const dispatch = (action: TripAction) => {
    const before = state;
    state = tripReducer(state, action);
    if (state.say && state.say !== before.say) said.push(state.say.text);
    queueMicrotask(() => rerouter.update(state));
  };
  const rerouter = createRerouter<Route>({
    request: (state) => new Promise((ok, no) => sent.push({ state, at: Date.now(), ok, fail: () => no(new Error('실패')) })),
    dispatch,
  });
  const settle = async () => { for (let i = 0; i < 20; i++) await null; };
  const act = async (action: TripAction) => { dispatch(action); await settle(); };
  const wait = async (ms: number) => { t.mock.timers.tick(ms); await settle(); };
  const go = (east: number, north = 0, more: Partial<Position> = {}) =>
    act({ type: 'move', position: { ...at(east, north), accuracy: 5, heading: 90, time: Date.now(), ...more }, now: Date.now() });
  const off = async (seconds: number, east = 100, north = 60) => {
    for (let i = 0; i < seconds; i++) { await wait(1000); await go(east, north); }
  };
  return {
    sent, said, act, wait, go, off, settle, stop: () => rerouter.stop(),
    get state() { return state; },
    ok: async (route: Route, i = sent.length - 1) => { sent[i].ok(route); await settle(); },
    fail: async (i = sent.length - 1) => { sent[i].fail(); await settle(); },
    confirm: (leg: number) => act({ type: 'confirm', leg, at: Date.now() }),
    source: (gps: boolean) => act({ type: 'restart', gps }),
  };
}

test('이탈하면 한 번 요청하고, 새 경로를 받으면 안내를 새로 시작한다', async (t) => {
  const app = setup(t);
  await app.go(100);
  await app.off(5);
  assert.deepEqual([app.sent.length, app.state.searching], [0, false]);
  await app.off(1);
  assert.deepEqual([app.sent.length, app.state.searching, app.said], [1, true, [SEARCHING]]);
  assert.equal(app.state.route, first);
  const route = fresh(0);
  await app.ok(route);
  assert.equal(app.state.route, route);
  assert.deepEqual([app.state.searching, app.state.say, app.state.guide.along], [false, null, 0]);
  await app.wait(1000);
  await app.go(120, 60);
  assert.deepEqual([app.sent.length, app.state.off.since], [1, null]);
  assert.ok(Math.abs(app.state.guide.along - 20) < 1);
});

test('재시도를 기다리는 중에 시계가 뒤로 바뀌어도 5초 안에 다시 요청한다', async (t) => {
  const app = setup(t);
  await app.off(6);
  await app.fail();
  const now = Date.now;
  Date.now = () => now() - 600_000;
  try {
    await app.off(4);
    assert.equal(app.sent.length, 1);
    await app.off(2);
    assert.equal(app.sent.length, 2);
  } finally {
    Date.now = now;
  }
});

test('기다리는 동안 움직였으면 새 경로에서 지금 위치부터 안내한다', async (t) => {
  const app = setup(t);
  await app.off(6);
  for (let i = 1; i <= 27; i++) { await app.wait(1000); await app.go(100 + i * 30, 60); }
  await app.ok(fresh(0));
  assert.ok(Math.abs(app.state.guide.along - 810) < 1);
  await app.wait(1000);
  await app.go(940, 60);
  assert.ok(Math.abs(app.state.guide.along - 840) < 1);
  assert.equal(app.state.off.since, null);
});

test('기다리는 동안 새 경로에서도 벗어났으면 새 경로의 처음부터 안내한다', async (t) => {
  const app = setup(t);
  await app.off(6);
  await app.off(5, 300, 160);
  await app.ok(fresh(0));
  assert.equal(app.state.guide.along, 0);
});

test('실패하면 기존 경로를 두고 5초마다 다시 요청하며, 음성은 한 번뿐이다', async (t) => {
  const app = setup(t);
  await app.off(6);
  for (let i = 1; i <= 3; i++) {
    await app.fail();
    assert.deepEqual([app.state.route, app.state.searching], [first, true]);
    await app.off(4);
    assert.equal(app.sent.length, i);
    await app.off(1);
    assert.equal(app.sent.length, i + 1);
    assert.equal(app.sent[i].at - app.sent[i - 1].at, 5000);
  }
  assert.deepEqual(app.said, [SEARCHING]);
  await app.ok(fresh(0));
  await app.off(25, 300, -60);
  assert.deepEqual(app.said, [SEARCHING, SEARCHING]);
});

test('위치 출처를 바꾸면 이전 위치로 요청하지 않고, 새 위치로 다시 판단한다', async (t) => {
  const app = setup(t);
  await app.off(6);
  await app.fail();
  await app.wait(20_000);
  assert.deepEqual([app.sent.length, app.state.searching], [1, true]);
  await app.source(false);
  await app.wait(20_000);
  assert.deepEqual([app.sent.length, app.state.searching], [1, false]);
  await app.act({ type: 'stray', on: true });
  for (let i = 0; i < 6; i++) await app.act({ type: 'tick' });
  assert.equal(app.sent.length, 2);
  await app.fail();
  await app.source(true);
  await app.wait(20_000);
  assert.equal(app.sent.length, 2);
  await app.off(5, 300);
  assert.equal(app.sent.length, 2);
  await app.off(1, 300);
  assert.deepEqual([app.sent.length, app.sent[2].state.position!.lng], [3, at(300).lng]);
});

test('멈춘 채 경로 벗어나기를 끄면 경로로 돌아오고 재탐색과 재시도를 취소한다', async (t) => {
  for (const waiting of ['응답', '재시도']) {
    const app = setup(t, first, false);
    for (let i = 0; i < 9; i++) await app.act({ type: 'tick' });
    const { along } = app.state.guide;
    await app.act({ type: 'stray', on: true });
    for (let i = 0; i < 6; i++) await app.act({ type: 'tick' });
    assert.deepEqual([app.sent.length, app.state.searching], [1, true]);
    if (waiting === '재시도') await app.fail();
    await app.act({ type: 'stray', on: false });
    assert.deepEqual([app.state.searching, app.state.guide.along, app.state.route], [false, along, first]);
    assert.ok(Math.abs(app.state.position!.lng - at(along).lng) < 1e-9 && Math.abs(app.state.position!.lat - 37.5) < 1e-9);
    if (waiting === '응답') await app.ok(fresh(0));
    await app.wait(30_000);
    assert.deepEqual([app.sent.length, app.state.route, app.state.searching], [1, first, false]);
    t.mock.timers.reset();
  }
});

test('새 경로가 같은 곳을 두 번 지나면 먼저 지나는 쪽에 맞춘다', async (t) => {
  const app = setup(t);
  await app.off(6);
  await app.off(1, 350, 68);
  const loop = [at(100, 60), at(400, 60), at(400, 360), at(200, 360), at(200, 68), at(900, 68)];
  await app.ok({ polyline: loop, maneuvers: [arrive(1792)] });
  assert.ok(Math.abs(app.state.guide.along - 250) < 1);
});

test('재탐색을 취소하면 찾는 중 음성을 멈추고, 다른 안내는 그대로 둔다', async (t) => {
  for (const cancel of [
    (app: ReturnType<typeof setup>) => app.source(false),
    (app: ReturnType<typeof setup>) => app.source(true),
    (app: ReturnType<typeof setup>) => app.go(50),
  ]) {
    const app = setup(t);
    await app.off(6);
    assert.equal(app.state.say!.text, SEARCHING);
    await cancel(app);
    assert.equal(app.state.say, null);
    t.mock.timers.reset();
  }
  const app = setup(t, first, false);
  await app.act({ type: 'stray', on: true });
  for (let i = 0; i < 6; i++) await app.act({ type: 'tick' });
  assert.equal(app.state.say!.text, SEARCHING);
  await app.act({ type: 'stray', on: false });
  assert.equal(app.state.say, null);
  for (let i = 0; i < 12; i++) await app.act({ type: 'tick' });
  const { say } = app.state;
  assert.equal(say!.text, '300m 앞에서 좌회전하세요');
  await app.act({ type: 'stray', on: true });
  await app.act({ type: 'stray', on: false });
  await app.source(true);
  assert.equal(app.state.say, say);
});

test('요청은 동시에 하나만 한다', async (t) => {
  const app = setup(t);
  await app.off(20);
  assert.equal(app.sent.length, 1);
  await app.confirm(0);
  await app.off(10);
  assert.deepEqual([app.sent.length, app.state.searching], [1, true]);
  await app.fail(0);
  assert.deepEqual([app.sent.length, app.sent[1].state.stage], [2, 1]);
});

test('새 경로를 받은 뒤 15초 동안은 다시 요청하지 않는다', async (t) => {
  const app = setup(t);
  await app.off(6);
  await app.ok(fresh(0));
  await app.off(14, 300, -60);
  assert.deepEqual([app.sent.length, app.state.searching, app.said.length], [1, false, 1]);
  await app.off(1, 300, -60);
  assert.deepEqual([app.sent.length, app.state.searching, app.said.length], [2, true, 2]);
});

test('재시도는 가장 최근 위치로 하고, 위치가 5초보다 오래되면 새 위치를 기다린다', async (t) => {
  const app = setup(t);
  await app.off(6);
  await app.fail();
  await app.off(5, 180, 70);
  assert.equal(app.sent.length, 2);
  assert.deepEqual([app.sent[1].state.position!.lat, app.sent[1].state.position!.lng], [at(180, 70).lat, at(180, 70).lng]);
  await app.wait(1000);
  await app.fail();
  await app.wait(5000);
  assert.equal(app.sent.length, 2);
  await app.go(190, 70, { accuracy: 80 });
  await app.go(190, 70, { time: Date.now() - 5100 });
  await app.wait(20_000);
  assert.equal(app.sent.length, 2);
  await app.go(200, 70);
  assert.deepEqual([app.sent.length, app.sent[2].state.position!.lng], [3, at(200, 70).lng]);
});

test('모의 주행에서는 위치가 오래됐는지 보지 않는다', async (t) => {
  const app = setup(t, first, false);
  await app.act({ type: 'stray', on: true });
  for (let i = 0; i < 6; i++) await app.act({ type: 'tick' });
  await app.fail();
  await app.wait(5000);
  assert.equal(app.sent.length, 2);
});

for (const speed of [1, 5]) {
  test(`${speed}배속에서도 재시도 5초와 새 경로 뒤 15초는 실제 시간이다`, async (t) => {
    const app = setup(t, first, false);
    const tick = async (ms: number) => {
      for (let i = 0; i < (ms * speed) / 1000; i++) { await app.wait(1000 / speed); await app.act({ type: 'tick' }); }
    };
    await app.act({ type: 'stray', on: true });
    await tick(6000 / speed);
    assert.equal(app.sent.length, 1);
    await app.fail();
    await tick(4000);
    assert.equal(app.sent.length, 1);
    await tick(1000);
    assert.deepEqual([app.sent.length, app.sent[1].at - app.sent[0].at], [2, 5000]);
    const received = Date.now();
    await app.ok(fresh(0, 0));
    assert.equal(app.state.stray, false);
    await app.act({ type: 'stray', on: true });
    await tick(14_000);
    assert.equal(app.sent.length, 2);
    await tick(2000);
    assert.deepEqual([app.sent.length, app.sent[2].at - received], [3, 15_000]);
  });
}

const cancels: Record<string, { stage: number; cancel: (app: ReturnType<typeof setup>) => Promise<void> | void }> = {
  '승차장 도착': { stage: 0, cancel: (app) => app.confirm(0) },
  '하차 확인': { stage: 1, cancel: (app) => app.confirm(1) },
  '운행 종료': { stage: 3, cancel: (app) => app.confirm(3) },
  '위치 출처 변경': { stage: 0, cancel: (app) => app.source(false) },
  '백그라운드 전환': { stage: 0, cancel: (app) => app.source(true) },
  '화면 이탈': { stage: 0, cancel: (app) => app.stop() },
  '경로 복귀': { stage: 0, cancel: (app) => app.go(110, 39) },
};

for (const [name, { stage, cancel }] of Object.entries(cancels)) {
  const lost = async (t: TestContext) => {
    const app = setup(t);
    for (let leg = 0; leg < stage; leg++) { await app.wait(2000); await app.confirm(leg); }
    await app.wait(2000);
    await app.off(6, stage * 1000 + 100);
    assert.equal(app.sent.length, 1);
    return app;
  };

  test(`${name}: 늦게 온 경로를 버린다`, async (t) => {
    const app = await lost(t);
    await cancel(app);
    const before = app.state;
    await app.ok(fresh(stage));
    assert.equal(app.state, before);
    assert.equal(app.state.route, first);
    await app.wait(30_000);
    assert.equal(app.sent.length, 1);
  });

  test(`${name}: 남은 재시도 타이머가 요청을 보내지 않는다`, async (t) => {
    const app = await lost(t);
    await app.fail();
    await app.wait(1000);
    await cancel(app);
    await app.wait(4900);
    await app.wait(30_000);
    assert.equal(app.sent.length, 1);
    if (name !== '화면 이탈') assert.equal(app.state.searching, false);
  });
}

test('확인을 누른 뒤에도 벗어나 있으면 5초를 새로 센 뒤 남은 곳만 요청한다', async (t) => {
  const app = setup(t);
  await app.off(6);
  await app.fail();
  await app.confirm(0);
  assert.equal(app.state.stage, 1);
  await app.off(5, 1000, 124);
  assert.equal(app.sent.length, 1);
  await app.off(1, 1000, 124);
  assert.deepEqual([app.sent.length, app.sent[1].state.stage], [2, 1]);
});

test('취소한 뒤 새로 시작한 재탐색은 이전 요청의 경로를 쓰지 않는다', async (t) => {
  const app = setup(t);
  await app.off(6);
  await app.go(100, 0);
  await app.off(6);
  assert.deepEqual([app.sent.length, app.state.searching], [1, true]);
  await app.ok(fresh(0), 0);
  assert.deepEqual([app.state.route, app.sent.length], [first, 2]);
  const route = fresh(0);
  await app.ok(route);
  assert.equal(app.state.route, route);
});

test('찾는 동안에는 이전 경로의 회전 안내를 말하지 않고, 돌아오면 이어서 말한다', async (t) => {
  const app = setup(t);
  await app.go(90);
  await app.off(6, 90);
  await app.off(5, 120);
  assert.deepEqual(app.said, [SEARCHING]);
  await app.go(120);
  assert.deepEqual(app.said, [SEARCHING, '300m 앞에서 좌회전하세요']);
});

test('도착한 뒤에는 멀어져도 요청하지 않는다', async (t) => {
  const app = setup(t);
  for (const east of [250, 500, 750, 980]) { await app.wait(1000); await app.go(east); }
  await app.off(20, 1000, 124);
  assert.deepEqual([app.sent.length, app.state.searching], [0, false]);
});

const where = (name: string, east: number) => ({ stop_id: name, ...at(east) });
const trip = { pickup: { name: 'B', ...at(1000) }, stops: [where('s1', 2000), where('s2', 3000), where('s3', 4000)] };

test('아직 가지 않은 곳만 순서대로 요청한다', () => {
  const ids = (stage: number) => {
    const { waypoints, destination } = routeBody(trip, stage, at(0));
    return [...waypoints, destination].map((p) => p.point_id);
  };
  assert.deepEqual([0, 1, 2, 3].map(ids), [['pickup', 's1', 's2', 's3'], ['s1', 's2', 's3'], ['s2', 's3'], ['s3']]);
  assert.deepEqual(routeBody(trip, 0, at(0)).waypoints[0], { point_id: 'pickup', ...at(1000) });
});

test('받은 좌표와 반올림한 방향을 보내고, 방향을 모르면 뺀다', () => {
  const origin = (heading: number | null) =>
    routeBody(trip, 0, { ...at(100, 60), heading, accuracy: 5, time: 0 }).origin;
  assert.deepEqual(origin(359.6), { point_id: 'start', ...at(100, 60), heading_degrees: 360 });
  assert.equal(origin(89.4).heading_degrees, 89);
  assert.equal(origin(0).heading_degrees, 0);
  assert.equal('heading_degrees' in origin(null), false);
  assert.equal('heading_degrees' in routeBody(trip, 0, at(0)).origin, false);
});
