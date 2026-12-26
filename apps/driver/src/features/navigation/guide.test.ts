import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  advanceLeg, carAt, hasArrived, instructionText, moveGuide, nextManeuver, pointAt, snapToRoute, startGuide, toPosition,
  type Maneuver, type Position, type Route,
} from './guide.ts';
import { overviewCamera } from './map-props.ts';

const METERS = 111_195;
const at = (east: number, north: number) => ({
  lat: 37.5 + north / METERS, lng: 127 + east / (METERS * Math.cos((37.5 * Math.PI) / 180)),
});
const here = (east: number, north: number, more: Partial<Position> = {}): Position =>
  ({ ...at(east, north), accuracy: 5, heading: null, time: 0, ...more });
const maneuver = (along_meters: number, more: Partial<Maneuver> = {}): Maneuver =>
  ({ type: 'turn', modifier: 'right', name: '', lat: 0, lng: 0, along_meters, point_id: null, ...more });
const arrive = (along: number) => maneuver(along, { type: 'arrive', modifier: null, point_id: `p${along}` });
const route = (points: [number, number][], maneuvers: Maneuver[]): Route =>
  ({ polyline: points.map(([e, n]) => at(e, n)), maneuvers });

const straight = route([[0, 0], [500, 0], [1000, 0]], [arrive(1000)]);
const near = (actual: number, expected: number, within = 1) =>
  assert.ok(Math.abs(actual - expected) <= within, `${actual} != ${expected}`);

function drive(on: Route, step: number, change: (p: Position) => Position = (p) => p) {
  const end = on.maneuvers.at(-1)!.along_meters;
  let guide = startGuide();
  const alongs = [0];
  for (let along = step; along <= end; along += step) {
    guide = moveGuide(guide, on, change({ ...pointAt(on, along), accuracy: 5, time: along })).guide;
    alongs.push(guide.along);
  }
  return alongs;
}

test('경로에서 떨어진 거리를 잰다', () => {
  const found = snapToRoute(straight, here(300, 10), 290, 0);
  near(found.offMeters, 10);
  near(found.along, 300);
  near(found.lat * 1e5, at(300, 0).lat * 1e5);
});

test('정확도가 50m보다 나쁜 위치는 버린다', () => {
  const guide = { ...startGuide(), along: 100 };
  assert.deepEqual(moveGuide(guide, straight, here(150, 0, { accuracy: 51 })), { guide, announce: null });
  near(moveGuide(guide, straight, here(150, 0, { accuracy: 50 })).guide.along, 150);
});

test('40m 넘게 벗어나면 진행 거리를 유지한다', () => {
  const found = snapToRoute(straight, here(300, 41), 290, 0);
  assert.equal(found.along, 290);
  near(found.offMeters, 41);
});

const there = route([[0, 0], [250, 0], [500, 0], [250, 0], [0, 0]], [maneuver(500, { modifier: 'uturn' }), arrive(1000)]);

test('갔던 길을 되돌아와도 위치가 건너뛰지 않는다', () => {
  for (const [name, change] of Object.entries({
    '방향 있음': (p: Position) => p,
    '방향 모름': (p: Position) => ({ ...p, heading: null }),
  })) for (const step of [7, 11, 13]) {
    const alongs = drive(there, step, change);
    alongs.slice(1).forEach((along, i) => {
      assert.ok(along >= alongs[i] && along - alongs[i] <= 30, `${name} ${step}: ${alongs[i]} → ${along}`);
    });
    near(alongs.at(-1)!, 1000, step + 1);
  }
});

test('유턴 뒤 반대 차로에 붙지 않는다', () => {
  const lanes = route([[0, 0], [300, 0], [300, 20], [0, 20]], [maneuver(300, { modifier: 'uturn' }), arrive(620)]);
  near(snapToRoute(lanes, here(280, 9, { heading: 270 }), 320, 0).along, 340);
  near(snapToRoute(lanes, here(280, 11, { heading: 90 }), 270, 0).along, 280);
  drive(lanes, 11).reduce((before, along) => {
    assert.ok(along >= before && along - before <= 30);
    return along;
  });
});

test('교차로에서 한 번 튀어도 다른 구간으로 넘어가지 않는다', () => {
  const crossing = route([[0, 0], [150, 0], [150, 50], [80, 50], [80, -100]], [arrive(420)]);
  for (const heading of [90, null]) {
    let guide = { ...startGuide(), along: 60 };
    guide = moveGuide(guide, crossing, here(80, 25, { heading })).guide;
    near(guide.along, 80);
    near(moveGuide(guide, crossing, here(91, 0, { heading })).guide.along, 91);
  }
});

test('위치를 잠시 못 받아도 300m 안에서 다시 이어진다', () => {
  near(snapToRoute(straight, here(550, 0), 300, 0).along, 550);
  assert.equal(snapToRoute(straight, here(650, 0), 300, 0).along, 300);
});

test('하차 확인 전에는 다음 구간으로 넘어가지 않는다', () => {
  const legs = route([[0, 0], [200, 0], [200, 20], [0, 20]], [arrive(195), maneuver(200), arrive(420)]);
  let guide = { ...startGuide(), along: 190 };
  guide = moveGuide(guide, legs, here(180, 20)).guide;
  assert.equal(guide.legIndex, 0);
  assert.ok(guide.along <= 195);
  guide = advanceLeg(guide, legs);
  assert.deepEqual([guide.legIndex, guide.along], [1, 195]);
  near(moveGuide(guide, legs, here(180, 20)).guide.along, 240);
  assert.equal(advanceLeg(guide, legs).legIndex, 1);
});

test('다음 안내와 도착은 지금 구간 것만 본다', () => {
  const list = [arrive(500), maneuver(550), arrive(900)];
  const next = nextManeuver(list, 480, 0)!;
  assert.deepEqual([next.maneuver.type, next.metersLeft], ['arrive', 20]);
  assert.equal(nextManeuver(list, 500, 1)!.maneuver, list[1]);
  assert.equal(nextManeuver(list, 551, 1)!.maneuver, list[2]);
  assert.equal(nextManeuver(list, 0, 2), null);
  assert.deepEqual([469, 470, 500].map((along) => hasArrived(list, along, 0)), [false, true, true]);
  assert.equal(hasArrived(list, 500, 1), false);
});

test('승차장 좌표가 아니라 경로 끝점으로 도착을 판정한다', () => {
  const pickup = route([[0, 0], [500, 0]], [{ ...arrive(500), ...at(500, 0) }]);
  const stand = at(500, 124);
  near(snapToRoute(pickup, { ...stand, accuracy: 5, heading: null, time: 0 }, 480, 0).offMeters, 124, 2);
  const along = (east: number) => moveGuide({ ...startGuide(), along: 440 }, pickup, here(east, 0)).guide.along;
  assert.equal(hasArrived(pickup.maneuvers, along(471), 0), true);
  assert.equal(hasArrived(pickup.maneuvers, along(468), 0), false);
});

test('안내 문구', () => {
  const text = (type: Maneuver['type'], modifier: Maneuver['modifier'], left: number) =>
    instructionText(maneuver(0, { type, modifier }), left);
  assert.equal(text('turn', 'right', 300), '300m 앞에서 우회전하세요');
  assert.equal(text('turn', 'left', 294), '290m 앞에서 좌회전하세요');
  assert.equal(text('turn', 'uturn', 1240), '1.2km 앞에서 유턴하세요');
  assert.equal(text('turn', 'left', 4), '잠시 후 좌회전하세요');
  assert.equal(text('fork', 'right', 300), '300m 앞에서 오른쪽 길로 가세요');
  assert.equal(text('fork', 'left', 100), '100m 앞에서 왼쪽 길로 가세요');
  assert.equal(text('arrive', null, 30), '목적지에 도착했습니다');
  assert.equal(text('arrive', null, 300), '300m 앞에 목적지가 있습니다');
});

const turning = route([[0, 0], [600, 0], [600, -300]], [maneuver(600), arrive(900)]);

function announcements(...left: number[]) {
  let guide = { ...startGuide(), along: 600 - left[0] };
  return left.map((meters) => {
    const moved = moveGuide(guide, turning, here(600 - meters, 0, { heading: 90 }));
    guide = moved.guide;
    return moved.announce;
  });
}

test('같은 안내를 반복하지 않는다', () => {
  assert.deepEqual(announcements(320, 290, 310, 250, 90, 80),
    [null, '290m 앞에서 우회전하세요', null, null, '90m 앞에서 우회전하세요', null]);
  assert.deepEqual(announcements(90, 80), ['90m 앞에서 우회전하세요', null]);
});

test('도착은 한 번만 알린다', () => {
  let guide = { ...startGuide(), along: 940 };
  const said = [960, 969, 971, 980, 1000].map((east) => {
    const moved = moveGuide(guide, straight, here(east, 0));
    guide = moved.guide;
    return moved.announce;
  });
  assert.deepEqual(said, [null, null, '목적지에 도착했습니다', null, null]);
});

test('도착한 뒤에는 남은 회전을 안내하지 않고 도착만 한 번 알린다', () => {
  const on = route([[0, 0], [985, 0], [985, -15]], [maneuver(985), arrive(1000)]);
  let guide = { ...startGuide(), along: 940 };
  const said = [here(960, 0), here(971, 0), here(980, 0), here(985, -5), here(985, -15)].map((position) => {
    const moved = moveGuide(guide, on, position);
    guide = moved.guide;
    return moved.announce;
  });
  assert.deepEqual(said, ['30m 앞에서 우회전하세요', '목적지에 도착했습니다', null, null, null]);
  assert.deepEqual([969, 970, 999].map((along) => nextManeuver(on.maneuvers, along, 0)!.maneuver.type), ['turn', 'arrive', 'arrive']);
});

test('한 번 도착하면 위치가 흔들려도 확인할 때까지 도착 상태다', () => {
  const legs = route([[0, 0], [1000, 0], [2000, 0]], [arrive(1000), arrive(2000)]);
  let guide = moveGuide({ ...startGuide(), along: 960 }, legs, here(975, 0)).guide;
  assert.equal(hasArrived(legs.maneuvers, guide.along, 0), true);
  for (const position of [here(950, 0), here(915, 0), here(975, 124), here(960, 0, { heading: 270 })]) {
    const moved = moveGuide(guide, legs, position);
    guide = moved.guide;
    assert.equal(hasArrived(legs.maneuvers, guide.along, 0), true);
    assert.equal(moved.announce, null);
  }
  guide = advanceLeg(guide, legs);
  assert.equal(hasArrived(legs.maneuvers, guide.along, 1), false);
});

test('좌표가 1개인 경로에서도 위치를 구한다', () => {
  const dot = route([[0, 0]], [arrive(0)]);
  assert.deepEqual(pointAt(dot, 0), { ...at(0, 0), heading: 0 });
  near(snapToRoute(dot, here(0, 20, { heading: 180 }), 0, 0).offMeters, 20);
  assert.deepEqual(carAt(dot, 0, here(0, 20)), { ...at(0, 0), heading: 0 });
  assert.equal(moveGuide(startGuide(), dot, here(0, 5)).announce, '목적지에 도착했습니다');
});

test('경로가 바뀌면 진행 거리와 안내 기록을 비운다', () => {
  assert.deepEqual(startGuide(), { along: 0, legIndex: 0, announced: [] });
  assert.equal(announcements(290)[0], announcements(290)[0]);
  assert.ok(announcements(290)[0]);
});

test('경로 위 위치와 진행 방향을 만든다', () => {
  near(pointAt(turning, 300).heading, 90, 0.1);
  near(pointAt(turning, 700).heading, 180, 0.1);
  near((pointAt(turning, 700).lat - at(600, -100).lat) * METERS, 0);
  near(pointAt(turning, 9999).lat * 1e5, at(600, -300).lat * 1e5);
});

test('승차장에서 바로 하는 유턴은 돌아서 출발할 때까지 안내한다', () => {
  const on = route([[0, 0], [300, 0], [0, 0]],
    [arrive(300), maneuver(300, { modifier: 'uturn' }), maneuver(500), arrive(600)]);
  let guide = advanceLeg({ ...startGuide(), along: 300 }, on);
  const step = (east: number, heading: number) => {
    const moved = moveGuide(guide, on, here(east, 0, { heading }));
    guide = moved.guide;
    return [nextManeuver(on.maneuvers, guide.along, 1)!.maneuver.modifier, moved.announce];
  };
  assert.deepEqual(step(300, 90), ['uturn', '유턴하세요']);
  assert.deepEqual(step(305, 90), ['uturn', null]);
  near(guide.along, 300);
  assert.deepEqual(step(289, 270), ['uturn', null]);
  assert.equal(step(275, 270)[0], 'right');
});

test('휴대폰 위치를 안내용 위치로 바꾼다', () => {
  const coords = { latitude: 37.5, longitude: 127, accuracy: 8, heading: 90, speed: 11 };
  assert.deepEqual(toPosition({ coords, timestamp: 5 }), { lat: 37.5, lng: 127, accuracy: 8, heading: 90, time: 5 });
  const heading = (more: object) => toPosition({ coords: { ...coords, ...more }, timestamp: 5 })!.heading;
  assert.equal(heading({ speed: 0, heading: 0 }), null);
  assert.equal(heading({ speed: null }), null);
  assert.equal(heading({ heading: -1 }), null);
  assert.equal(heading({ heading: null }), null);
  assert.equal(toPosition({ coords: { ...coords, accuracy: null }, timestamp: 5 }), null);
  assert.equal(toPosition({ coords: { ...coords, accuracy: -1 }, timestamp: 5 }), null);
});

test('경로 근처에서는 차를 경로 위에, 벗어나면 실제 위치에 그린다', () => {
  near(carAt(straight, 300, here(300, 15)).lat * 1e5, at(300, 0).lat * 1e5);
  assert.equal(carAt(straight, 300, here(300, 15)).heading, 90);
  assert.equal(carAt(straight, 300, here(300, 15, { heading: 80 })).heading, 80);
  near(carAt(straight, 300, here(300, 60)).lat * 1e5, at(300, 60).lat * 1e5);
  assert.deepEqual(carAt(straight, 300, null), pointAt(straight, 300));
});

test('전체 보기 카메라에 경로와 정류장이 모두 들어온다', () => {
  const camera = overviewCamera([at(0, 0), at(3000, 600)], 390);
  const metersPerPoint = (78_271.5 * Math.cos((camera.latitude * Math.PI) / 180)) / 2 ** camera.zoom;
  assert.ok(390 * metersPerPoint > 3000 * 1.5 && 390 * metersPerPoint < 3000 * 2.5);
  assert.ok(186 * metersPerPoint > 600 * 1.5);
  near(camera.longitude * 1e5, at(1500, 0).lng * 1e5);
  assert.ok(Number.isFinite(overviewCamera([at(0, 0)], 390).zoom));
});
