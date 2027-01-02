import assert from 'node:assert/strict';
import { test } from 'node:test';

import { hasArrived, nextManeuver, pointAt, sliceRoute, snapToRoute, spokenText, type Maneuver, type Position, type Route } from './guide.ts';
import { arrivalTime, isLost, simulate, startTrip, tripLine, tripReducer, type TripAction, type TripState } from './trip.ts';

const METERS = 111_195;
const at = (east: number) => ({ lat: 37.5, lng: 127 + east / (METERS * Math.cos((37.5 * Math.PI) / 180)) });
const arrive = (along: number): Maneuver =>
  ({ type: 'arrive', modifier: null, name: '', ...at(along), along_meters: along, point_id: `p${along}` });
const route: Route = { polyline: [at(0), at(4000)], maneuvers: [arrive(1000), arrive(2000), arrive(3000), arrive(4000)] };

const run = (state: TripState, ...actions: TripAction[]) => actions.reduce((s, a) => tripReducer(s, a), state);
const confirm = (leg: number, at: number): TripAction => ({ type: 'confirm', leg, at });
const begin = () => startTrip(route);

function changeRoute(state: TripState, route: Route) {
  let lost = run(state, { type: 'restart', gps: false }, { type: 'stray', on: true });
  for (let i = 0; i < 6; i++) lost = run(lost, { type: 'tick' });
  lost = run(lost, { type: 'search', now: 0 });
  return run(lost, { type: 'reroute', route, id: lost.searches, now: 0 });
}

function drive(state: TripState, ticks: number) {
  for (let i = 0; i < ticks; i++) state = tripReducer(state, { type: 'move', position: simulate(state) });
  return state;
}

test('승차장 도착, 민지, 윤서, 지호, 종료 순서로만 간다', () => {
  let state = begin();
  assert.equal(state.stage, 0);
  for (const stage of [1, 2, 3, 4]) {
    state = run(state, confirm(stage - 1, stage * 10_000));
    assert.equal(state.stage, stage);
    assert.equal(state.guide.legIndex, Math.min(stage, 3));
  }
  assert.deepEqual(state.confirmedAt, [10_000, 20_000, 30_000, 40_000]);
  assert.equal(run(state, confirm(4, 90_000)), state);
});

test('하차 확인을 두 번 눌러도 한 명만 내린다', () => {
  const minji = run(begin(), confirm(0, 10_000));
  assert.equal(run(minji, confirm(1, 20_000), confirm(1, 20_050)).stage, 2);
  assert.equal(run(minji, confirm(1, 20_000), confirm(2, 20_300)).stage, 2);
  assert.equal(run(minji, confirm(1, 20_000), confirm(2, 21_000)).stage, 3);
});

test('휴대폰 시계가 뒤로 바뀌어도 하차를 확인할 수 있고, 두 번 눌러도 한 명만 내린다', () => {
  const minji = run(begin(), confirm(0, 1_000_000), confirm(1, 1_010_000));
  const back = run(minji, confirm(2, 410_000));
  assert.deepEqual([back.stage, back.confirmedAt.at(-1)], [3, 410_000]);
  assert.equal(run(back, confirm(2, 410_050)), back);
  assert.equal(run(back, confirm(3, 410_300)), back);
  assert.equal(run(back, confirm(3, 409_950)), back);
  assert.equal(run(back, confirm(3, 411_000)).stage, 4);
});

test('도착 전에도 확인할 수 있고, 누르지 않으면 넘어가지 않는다', () => {
  const early = drive(begin(), 3);
  assert.equal(run(early, confirm(0, 10_000)).stage, 1);
  const waiting = drive(begin(), 200);
  assert.equal(waiting.stage, 0);
  assert.ok(Math.abs(waiting.guide.along - 1000) < 1);
  assert.deepEqual(drive(waiting, 1).position?.lng, waiting.position?.lng);
});

test('모의 주행은 갱신마다 1초, 시속 40km로 움직인다', () => {
  const first = drive(begin(), 1);
  const second = drive(first, 1);
  assert.equal(second.position!.time - first.position!.time, 1000);
  assert.ok(Math.abs(second.guide.along - first.guide.along - 40 / 3.6) < 0.1);
});

test('승차장부터 마지막 하차까지 모의 주행이 끊기지 않는다', () => {
  let state = begin();
  for (const stage of [0, 1, 2, 3]) {
    state = drive(state, 100);
    assert.ok(Math.abs(state.guide.along - (stage + 1) * 1000) < 1);
    state = run(state, confirm(stage, (stage + 1) * 10_000));
  }
  assert.equal(state.stage, 4);
});

test('종료 뒤에는 위치를 받아도 바뀌지 않는다', () => {
  let state = begin();
  for (const leg of [0, 1, 2, 3]) state = run(state, confirm(leg, (leg + 1) * 10_000));
  assert.equal(run(state, { type: 'move', position: { ...at(100), accuracy: 5, heading: 90, time: 0 } }), state);
});

test('남은 거리의 비율로 도착 시각을 구한다', () => {
  const legs = [{ distance_meters: 1000, duration_seconds: 100 }, { distance_meters: 1000, duration_seconds: 200 }];
  assert.equal(arrivalTime(legs, route.maneuvers, 500, 0, 0, 0), 50_000);
  assert.equal(arrivalTime(legs, route.maneuvers, 500, 0, 1, 0), 250_000);
  assert.equal(arrivalTime(legs, route.maneuvers, 1500, 1, 1, 0), 100_000);
});

test('경로선을 구간만큼 자른다', () => {
  const part = sliceRoute(route, 1000, 3000);
  assert.equal(part.length, 2);
  assert.ok(Math.abs(part[0].lng - at(1000).lng) < 1e-9 && Math.abs(part[1].lng - at(3000).lng) < 1e-9);
  const bent: Route = { ...route, polyline: [at(0), at(500), at(1500), at(4000)] };
  assert.equal(sliceRoute(bent, 0, 1000).length, 3);
  assert.equal(nextManeuver(route.maneuvers, 0, 0)!.maneuver.along_meters, 1000);
  assert.ok(pointAt(route, 0).lng === at(0).lng);
});

test('새 안내가 있을 때만 말할 내용이 바뀌고 같은 안내를 반복하지 않는다', () => {
  const turn: Maneuver = { ...arrive(500), type: 'turn', modifier: 'left', point_id: null };
  const on: Route = { ...route, maneuvers: [turn, ...route.maneuvers] };
  let state = startTrip(on);
  assert.equal(state.say, null);
  const said: string[] = [];
  for (let i = 0; i < 100; i++) {
    const before = state.say;
    state = tripReducer(state, { type: 'tick' });
    if (state.say !== before) said.push(state.say!.text);
  }
  assert.deepEqual(said, ['300m 앞에서 좌회전하세요', '90m 앞에서 좌회전하세요', '좌회전하세요', '목적지에 도착했습니다']);
  assert.equal(run(state, confirm(0, 10_000)).say, null);
  assert.equal(run(state, confirm(2, 10_000)).say, state.say);
});

test('재탐색해 구간 번호가 바뀐 뒤에도 도착 장소 이름이 맞고, 새 경로에서 직진 안내를 다시 한다', () => {
  const places = { p1000: 'B구역 3번 칸', p2000: '잠실새내역', p3000: '잠실역', p4000: '석촌역' };
  let state = run(startTrip(route, 3, places), confirm(0, 10_000), confirm(1, 20_000));
  state = changeRoute(state, remaining(2100, 3000, 4000));
  assert.deepEqual([state.stage, state.guide.legIndex], [2, 0]);
  assert.equal(drive(state, 100).say!.text, '잠실역에 도착했습니다');
  const last = changeRoute({ ...run(state, confirm(2, 30_000)), reroutedAt: -Infinity }, remaining(1500, 4000));
  assert.equal(last.say, null);
  assert.equal(drive(last, 1).say!.text, '약 2.5km 계속 직진하세요');
  assert.equal(drive(last, 300).say!.text, '석촌역에 도착했습니다');
});

test('거리 단위를 우리말로 읽는다', () => {
  assert.equal(spokenText('300m 앞에서 좌회전하세요'), '300미터 앞에서 좌회전하세요');
  assert.equal(spokenText('1.3km 앞에 목적지가 있습니다'), '1.3킬로미터 앞에 목적지가 있습니다');
});

test('정확도가 나쁜 위치는 차를 움직이지 않는다', () => {
  const state = drive(begin(), 3);
  assert.equal(run(state, { type: 'move', position: { ...at(500), accuracy: 80, heading: 90, time: 0 } }), state);
});

const remaining = (start: number, ...ends: number[]): Route =>
  ({ polyline: [at(start), at(ends.at(-1)!)], maneuvers: ends.map((end) => ({ ...arrive(end), along_meters: end - start })) });
const LEG = { distance_meters: 1000, duration_seconds: 100 };

for (const stage of [0, 1, 2, 3]) {
  test(`단계 ${stage}에서 경로가 바뀌어도 남은 순서와 운행 종료가 맞는다`, () => {
    let state = begin();
    for (let leg = 0; leg < stage; leg++) state = run(state, confirm(leg, (leg + 1) * 10_000));
    const before = state.confirmedAt;
    const start = stage * 1000 + 100;
    const ends = [1000, 2000, 3000, 4000].slice(stage);
    const changed = remaining(start, ...ends);
    state = changeRoute(drive(state, 5), changed);

    assert.equal(state.route, changed);
    assert.deepEqual([state.stage, state.guide, state.say], [stage, { along: 0, legIndex: 0, announced: [] }, null]);
    assert.equal(state.confirmedAt, before);
    const line = tripLine(state);
    assert.ok(Math.abs(line[0].lng - at(start).lng) < 1e-9);
    assert.ok(Math.abs(line.at(-1)!.lng - at(stage ? 4000 : 1000).lng) < 1e-9);

    for (let leg = stage; leg <= 3; leg++) {
      assert.equal(state.guide.legIndex, leg - stage);
      const end = (leg + 1) * 1000 - start;
      const { along, legIndex } = state.guide;
      const legs = ends.map(() => LEG);
      assert.equal(nextManeuver(changed.maneuvers, along, legIndex)!.metersLeft, end - along);
      assert.equal(arrivalTime(legs, changed.maneuvers, along, legIndex, legIndex, 0), (end - along) * 100);
      state = drive(state, 100);
      assert.ok(Math.abs(state.guide.along - end) < 1);
      state = run(state, confirm(leg, (leg + 1) * 10_000));
      assert.equal(state.stage, leg + 1);
    }
    assert.deepEqual(state.confirmedAt, [10_000, 20_000, 30_000, 40_000]);
    assert.equal(run(state, { type: 'tick' }), state);
    assert.equal(run(state, { type: 'reroute', route, id: state.searches, now: 0 }), state);
  });
}

test('승차장 도착 뒤에는 지나온 길을 빼고 남은 하차지까지의 경로선을 그린다', () => {
  const ends = (state: TripState) => {
    const line = tripLine(state);
    return [line[0], line.at(-1)!].map((p) => Math.round((p.lng - 127) * METERS * Math.cos((37.5 * Math.PI) / 180)));
  };
  assert.deepEqual(ends(begin()), [0, 1000]);
  assert.deepEqual(ends(run(begin(), confirm(0, 10_000))), [1000, 4000]);
  assert.deepEqual(ends(run(begin(), confirm(0, 10_000), confirm(1, 20_000))), [2000, 4000]);
  const again = changeRoute(run(begin(), confirm(0, 10_000)), remaining(1200, 2000, 3000, 4000));
  assert.deepEqual(ends(again), [1200, 4000]);
  assert.deepEqual(ends(run(again, confirm(1, 20_000))), [2000, 4000]);
});

test('좌표가 1개인 경로는 바로 도착 상태이고 끝까지 오류가 없다', () => {
  const dot: Route = { polyline: [at(0)], maneuvers: [arrive(0)] };
  const last = changeRoute(run(begin(), confirm(0, 10_000), confirm(1, 20_000), confirm(2, 30_000)), dot);
  const arrived = (state: TripState) => hasArrived(state.route.maneuvers, state.guide.along, state.guide.legIndex);
  assert.equal(arrived(last), true);
  assert.deepEqual(tripLine(last), []);
  const moved = run(last, { type: 'tick' }, { type: 'move', position: { ...at(5), accuracy: 5, heading: 180, time: 9000 } });
  assert.equal(arrived(moved), true);
  assert.equal(moved.say!.text, '목적지에 도착했습니다');
  assert.equal(run(moved, confirm(3, 40_000)).stage, 4);
  assert.equal(arrived(startTrip(dot)), true);
});

test('첫 구간만 0m인 경로는 바로 도착이고 확인하면 다음 구간으로 간다', () => {
  let state = startTrip({ polyline: [at(0), at(1000)], maneuvers: [arrive(0), arrive(1000)] });
  const arrived = () => hasArrived(state.route.maneuvers, state.guide.along, state.guide.legIndex);
  assert.deepEqual([arrived(), tripLine(state)], [true, []]);
  state = drive(state, 3);
  assert.deepEqual([arrived(), state.guide.along], [true, 0]);
  state = run(state, confirm(0, 10_000));
  assert.deepEqual([arrived(), tripLine(state).length], [false, 2]);
  state = drive(state, 100);
  assert.equal(arrived(), true);
  assert.equal(run(state, confirm(1, 20_000)).stage, 2);
});

const side = (east: number, north: number) => ({ lat: 37.5 + north / METERS, lng: at(east).lng });
const gps = (seconds: number, east: number, north = 0, more: Partial<Position> = {}, age = 0): TripAction =>
  ({ type: 'move', position: { ...side(east, north), accuracy: 5, heading: 90, time: seconds * 1000, ...more }, now: (seconds + age) * 1000 });
const off = (from: number, to: number, more: Partial<Position> = {}, age = 0) =>
  Array.from({ length: to - from + 1 }, (_, i) => gps(from + i, 100, 60, more, age));

test('40m 넘게 벗어난 상태가 5초 이어져야 이탈이다', () => {
  const start = run(begin(), gps(0, 100));
  assert.equal(isLost(start), false);
  assert.equal(isLost(run(start, ...off(1, 2))), false);
  assert.equal(isLost(run(start, ...off(1, 5))), false);
  assert.equal(isLost(run(start, ...off(1, 6))), true);
  const north = (meters: number) => run(start, ...[1, 2, 3, 4, 5, 6, 7].map((s) => gps(s, 100, meters)));
  assert.equal(isLost(north(39)), false);
  assert.equal(isLost(north(41)), true);
});

test('반대 방향으로 가는 것도 이탈이다', () => {
  const back = [1, 2, 3, 4, 5, 6].map((s) => gps(s, 500 - s * 10, 0, { heading: 270 }));
  assert.equal(isLost(run(begin(), gps(0, 500), ...back)), true);
});

test('한 번 튄 위치나 돌아온 뒤에는 처음부터 다시 센다', () => {
  const start = run(begin(), gps(0, 100));
  assert.equal(isLost(run(start, gps(1, 100, 60), ...[2, 3, 4, 5, 6, 7].map((s) => gps(s, 100)))), false);
  assert.equal(isLost(run(start, ...off(1, 4), gps(5, 100), ...off(6, 10))), false);
  assert.equal(isLost(run(start, ...off(1, 4), gps(5, 100), ...off(6, 11))), true);
});

test('부정확하거나 오래됐거나 시각이 거꾸로 간 위치는 버린다', () => {
  const start = run(begin(), gps(10, 100));
  assert.equal(run(start, ...off(11, 20, { accuracy: 51 })), start);
  assert.equal(run(start, ...off(11, 20, { accuracy: 80 })), start);
  assert.equal(run(start, ...off(11, 20, {}, 5.1)), start);
  assert.notEqual(run(start, ...off(11, 20, {}, 5)), start);
  assert.equal(run(start, ...[5, 6, 7, 8, 9].map((s) => gps(s, 100, 60, {}, 10 - s))), start);
  assert.equal(isLost(run(start, ...off(11, 14), gps(9, 100), ...off(15, 16))), true);
  assert.equal(isLost(run(start, ...off(11, 14), ...off(15, 18, { accuracy: 80 }), gps(19, 100, 60))), false);
});

test('유효한 위치 사이가 3초를 넘으면 처음부터 다시 센다', () => {
  assert.equal(isLost(run(begin(), gps(0, 100, 60), gps(6, 100, 60))), false);
  assert.equal(isLost(run(begin(), gps(0, 100, 60), gps(3, 100, 60), gps(6, 100, 60))), true);
  assert.equal(isLost(run(begin(), gps(0, 100, 60), gps(3.1, 100, 60), gps(6, 100, 60))), false);
  assert.equal(isLost(run(begin(), gps(0, 100, 60), gps(3.1, 100, 60), gps(6, 100, 60), gps(8.1, 100, 60))), true);
});

test('도착한 뒤에는 벗어나도 이탈이 아니고, 확인을 누르면 다시 판단한다', () => {
  const pickup = run(begin(), ...[0, 1, 2, 3, 4].map((s) => gps(s, 200 * (s + 1))));
  assert.equal(hasArrived(pickup.route.maneuvers, pickup.guide.along, 0), true);
  const stand = Array.from({ length: 10 }, (_, i) => gps(5 + i, 1000, 124));
  const waiting = run(pickup, ...stand);
  assert.equal(isLost(waiting), false);
  const left = run(waiting, confirm(0, 15_000));
  assert.equal(isLost(run(left, ...[15, 16, 17, 18, 19].map((s) => gps(s, 1000, 124)))), false);
  assert.equal(isLost(run(left, ...[15, 16, 17, 18, 19, 20].map((s) => gps(s, 1000, 124)))), true);
});

test('확인과 위치 출처 변경마다 이탈 판단을 처음부터 한다', () => {
  const almost = run(begin(), ...off(0, 4));
  for (const action of [confirm(0, 5000), { type: 'restart', gps: true }, { type: 'restart', gps: false }] as TripAction[]) {
    assert.equal(isLost(run(almost, action, gps(5, 100, 60))), false);
    assert.equal(isLost(run(run(almost, gps(5, 100, 60)), action)), false);
  }
});

test('모의 주행과 GPS를 오가도 새 위치를 받고, 한 번 벗어난 위치로는 이탈이 아니다', () => {
  const simulated = drive(run(begin(), gps(1000, 100), { type: 'restart', gps: false }), 20);
  assert.equal(run(simulated, gps(1005, 330)), simulated);
  const real = run(simulated, { type: 'restart', gps: true }, gps(1005, 330));
  assert.equal(real.position!.time, 1_005_000);
  assert.equal(isLost(run(run(begin(), { type: 'restart', gps: false }, { type: 'stray', on: true }, { type: 'tick' }, { type: 'tick' }), { type: 'restart', gps: true }, gps(1005, 100, 60))), false);
});

test('경로 벗어나기를 켜면 끌 때까지 60m 떨어져 있고, 끄면 경로로 돌아온다', () => {
  const square = [side(0, 0), side(500, 0), side(500, 500), side(0, 500)];
  const bent: Route = { polyline: square, maneuvers: [{ ...arrive(1500), ...side(0, 500) }] };
  for (const [name, on] of Object.entries({ 곧은길: route, 모퉁이: bent })) for (const ticks of [5, 40, 43, 44, 45, 46, 60]) {
    const before = drive(startTrip(on), ticks);
    let state = run(before, { type: 'stray', on: true });
    for (let i = 1; i <= 20; i++) {
      state = run(state, { type: 'tick' });
      const { offMeters } = snapToRoute(on, state.position!, state.guide.along, 0);
      assert.ok(Math.abs(offMeters - 60) < 1, `${name} ${ticks}: ${offMeters}`);
      assert.equal(isLost(state), i >= 6);
    }
    assert.equal(state.guide.along, before.guide.along);
    const back = run(state, { type: 'stray', on: false }, { type: 'tick' });
    assert.equal(isLost(back), false);
    assert.ok(Math.abs(back.guide.along - before.guide.along - 40 / 3.6) < 0.1);
  }
  const rerouted = run(changeRoute(begin(), route), { type: 'tick' });
  assert.ok(snapToRoute(route, rerouted.position!, rerouted.guide.along, 0).offMeters < 1);
});

test('확인하거나 경로가 바뀌거나 앱이 돌아와도 늦게 온 이전 GPS 위치는 버린다', () => {
  const lost = run(begin(), ...off(0, 6), { type: 'search', now: 6000 });
  const after: Record<string, TripAction> = {
    확인: confirm(0, 7000), '새 경로': { type: 'reroute', route, id: lost.searches, now: 7000 }, '앱 복귀': { type: 'restart', gps: true },
  };
  for (const [name, action] of Object.entries(after)) {
    const state = run(lost, action);
    assert.equal(run(state, gps(4, 300, 0, {}, 3)), state, name);
    assert.equal(run(state, gps(7, 100, 60)).position!.time, 7000, name);
    assert.equal(isLost(run(state, ...off(7, 11))), false, name);
    assert.equal(isLost(run(state, ...off(7, 12))), true, name);
  }
});

test('휴대폰 시계가 뒤로 바뀌면 바뀐 시각부터 위치를 다시 받고 이탈도 판단한다', () => {
  const lost = run(begin(), ...off(1000, 1006), { type: 'search', now: 1_006_000 });
  const before = run(lost, { type: 'reroute', route, id: lost.searches, now: 1_006_000 }, gps(1007, 100));
  assert.equal(run(before, gps(1003, 110)), before);
  const back = run(before, gps(400, 110));
  assert.equal(back.position!.time, 400_000);
  assert.ok(Math.abs(back.guide.along - 110) < 1);
  assert.equal(run(back, gps(399, 120)), back);
  const again = run(back, ...off(401, 416));
  assert.equal(isLost(run(back, ...off(401, 405))), false);
  assert.equal(isLost(again), true);
  assert.equal(run(again, { type: 'search', now: 414_999 }).searching, false);
  assert.equal(run(again, { type: 'search', now: 416_000 }).searching, true);
});

test('같은 입력으로 두 번 불러도 결과가 같다', () => {
  const state = run(begin(), ...off(0, 4));
  const copy = structuredClone(state);
  assert.deepEqual(run(state, gps(5, 100, 60)), run(state, gps(5, 100, 60)));
  assert.deepEqual(state, copy);
});

test('번호가 다른 경로는 버리고, 새 경로 뒤 15초 안에는 찾기를 시작하지 않는다', () => {
  const lost = run(begin(), ...off(0, 5));
  const searching = run(lost, { type: 'search', now: 0 });
  assert.equal(searching.searching, true);
  assert.equal(run(searching, { type: 'search', now: 0 }), searching);
  assert.equal(run(searching, { type: 'reroute', route, id: searching.searches - 1, now: 0 }), searching);
  assert.equal(run(begin(), { type: 'search', now: 0 }).searching, false);
  const again = run(searching, { type: 'reroute', route, id: searching.searches, now: 0 }, ...off(6, 11));
  assert.equal(isLost(again), true);
  assert.equal(run(again, { type: 'search', now: 14_999 }), again);
  assert.equal(run(again, { type: 'search', now: 15_000 }).searching, true);
});
