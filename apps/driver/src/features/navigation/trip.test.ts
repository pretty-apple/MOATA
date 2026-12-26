import assert from 'node:assert/strict';
import { test } from 'node:test';

import { hasArrived, nextManeuver, pointAt, sliceRoute, spokenText, type Maneuver, type Route } from './guide.ts';
import { arrivalTime, simulate, startTrip, tripLine, tripReducer, type TripAction, type TripState } from './trip.ts';

const METERS = 111_195;
const at = (east: number) => ({ lat: 37.5, lng: 127 + east / (METERS * Math.cos((37.5 * Math.PI) / 180)) });
const arrive = (along: number): Maneuver =>
  ({ type: 'arrive', modifier: null, name: '', ...at(along), along_meters: along, point_id: `p${along}` });
const route: Route = { polyline: [at(0), at(4000)], maneuvers: [arrive(1000), arrive(2000), arrive(3000), arrive(4000)] };

const run = (state: TripState, ...actions: TripAction[]) => actions.reduce((s, a) => tripReducer(s, a), state);
const confirm = (leg: number, at: number): TripAction => ({ type: 'confirm', leg, at });
const begin = () => startTrip(route);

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
  assert.deepEqual(said, ['290m 앞에서 좌회전하세요', '90m 앞에서 좌회전하세요', '목적지에 도착했습니다']);
  assert.equal(run(state, confirm(0, 10_000)).say, null);
  assert.equal(run(state, confirm(2, 10_000)).say, state.say);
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
    state = run(drive(state, 5), { type: 'reroute', route: changed });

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
    assert.equal(run(state, { type: 'reroute', route }), state);
  });
}

test('승차장 도착 뒤에는 남은 하차지까지의 경로선을 그린다', () => {
  const ends = (state: TripState) => {
    const line = tripLine(state);
    return [line[0], line.at(-1)!].map((p) => Math.round((p.lng - 127) * METERS * Math.cos((37.5 * Math.PI) / 180)));
  };
  assert.deepEqual(ends(begin()), [0, 1000]);
  assert.deepEqual(ends(run(begin(), confirm(0, 10_000))), [1000, 4000]);
  assert.deepEqual(ends(run(begin(), confirm(0, 10_000), confirm(1, 20_000))), [1000, 4000]);
  const again = run(begin(), confirm(0, 10_000), { type: 'reroute', route: remaining(1200, 2000, 3000, 4000) });
  assert.deepEqual(ends(again), [1200, 4000]);
  assert.deepEqual(ends(run(again, confirm(1, 20_000))), [1200, 4000]);
});

test('좌표가 1개인 경로는 바로 도착 상태이고 끝까지 오류가 없다', () => {
  const dot: Route = { polyline: [at(0)], maneuvers: [arrive(0)] };
  const last = run(begin(), confirm(0, 10_000), confirm(1, 20_000), confirm(2, 30_000), { type: 'reroute', route: dot });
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
