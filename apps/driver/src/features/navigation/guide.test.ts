import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  advanceLeg, announceText, arrowsOn, carAt, createSpeaker, hasArrived, instructionText, moveGuide, nextManeuver, pointAt, snapToRoute, spokenText, startGuide, toPosition,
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

const said = (on: Route, start: number, points: number[], legIndex = 0) => {
  let guide = { ...startGuide(), along: start, legIndex };
  return points.map((along) => {
    const moved = moveGuide(guide, on, { ...pointAt(on, along), accuracy: 5, time: 0 });
    guide = moved.guide;
    return moved.announce;
  });
};
const announcements = (...left: number[]) => said(turning, 600 - left[0], left.map((meters) => 600 - meters));

test('같은 안내를 반복하지 않는다', () => {
  assert.deepEqual(announcements(320, 290, 310, 250, 90, 80),
    [null, '300m 앞에서 우회전하세요', null, null, '90m 앞에서 우회전하세요', null]);
  assert.deepEqual(announcements(90, 80), ['90m 앞에서 우회전하세요', null]);
});

test('300m, 100m, 30m에서 한 번씩만 말하고 GPS가 흔들려도 반복하지 않는다', () => {
  assert.deepEqual(announcements(310, 295, 308, 290), [null, '300m 앞에서 우회전하세요', null, null]);
  assert.deepEqual(announcements(110, 98, 104, 96), [null, '100m 앞에서 우회전하세요', null, null]);
  assert.deepEqual(announcements(34, 28, 33, 27), ['30m 앞에서 우회전하세요', '우회전하세요', null, null]);
});

test('여러 시점을 건너뛰면 가장 가까운 안내만 하고 지나친 안내는 나중에도 하지 않는다', () => {
  assert.deepEqual(announcements(350, 20, 28, 45, 15), [null, '우회전하세요', null, null, null]);
});

test('150m 안에서 시작하면 300m용 안내를 건너뛰고 100m부터 말한다', () => {
  assert.deepEqual(announcements(148, 120, 99, 140), [null, null, '100m 앞에서 우회전하세요', null]);
  assert.deepEqual(announcements(160, 140, 99), ['200m 앞에서 우회전하세요', null, '100m 앞에서 우회전하세요']);
});

function speaker() {
  const log: string[] = [];
  const ends: (() => void)[] = [];
  const say = createSpeaker({ speak: (text, onEnd) => { log.push(text); ends.push(onEnd); }, stop: () => log.push('멈춤') });
  return { log, ends, say };
}

test('하던 말을 끝내고 가장 최근 안내만 이어서 말한다', () => {
  const { log, ends, say } = speaker();
  say('가', 0);
  say('나', 1000);
  say('다', 1500);
  assert.deepEqual(log, ['멈춤', '가']);
  ends[0]();
  assert.deepEqual(log, ['멈춤', '가', '멈춤', '다']);
  ends[1]();
  assert.equal(log.length, 4);
});

test('안내가 취소되면 바로 멈추고, 기다리던 말도 하지 않는다', () => {
  const { log, ends, say } = speaker();
  say('가', 0);
  say('나', 1000);
  say(null, 1200);
  ends[0]();
  assert.deepEqual(log, ['멈춤', '가', '멈춤']);
  say('다', 2000);
  say('라', 2100);
  ends[0]();
  assert.deepEqual(log, ['멈춤', '가', '멈춤', '멈춤', '다']);
  ends[1]();
  assert.equal(log.at(-1), '라');
});

test('급한 안내는 하던 말을 멈추고 바로 말한다', () => {
  const { log, ends, say } = speaker();
  say('가', 0);
  say('나', 500);
  say('다시 찾기', 1000, true);
  assert.deepEqual(log, ['멈춤', '가', '멈춤', '다시 찾기']);
  ends[0]();
  ends[1]();
  assert.equal(log.length, 4);
});

test('끝났다는 신호가 오지 않아도 10초 뒤의 안내는 말한다', () => {
  const { log, say } = speaker();
  say('가', 0);
  say('나', 9_000);
  say('다', 10_000);
  assert.deepEqual(log, ['멈춤', '가', '멈춤', '다']);
});

test('도로 이름을 넣어 말하고, 이름이 없으면 넣지 않는다', () => {
  const text = (more: Partial<Maneuver>, left: number) => announceText(maneuver(0, more), left);
  assert.equal(text({ name: '올림픽로' }, 300), '300m 앞에서 올림픽로 방면으로 우회전하세요');
  assert.equal(text({ name: '올림픽로', modifier: 'uturn' }, 300), '300m 앞에서 올림픽로 방면으로 유턴하세요');
  assert.equal(text({ name: '올림픽로', type: 'fork', modifier: 'left' }, 300), '300m 앞에서 올림픽로 방면 왼쪽 길로 가세요');
  assert.equal(text({}, 300), '300m 앞에서 우회전하세요');
  assert.equal(text({ name: '올림픽로' }, 30), '우회전하세요');
  assert.equal(instructionText(maneuver(0, { name: '올림픽로' }), 300), '300m 앞에서 우회전하세요');
});

test('음성 거리는 100m 단위, 100m 이하는 10m 단위다', () => {
  const text = (left: number) => spokenText(announceText(maneuver(0), left));
  assert.equal(text(290), '300미터 앞에서 우회전하세요');
  assert.equal(text(240), '200미터 앞에서 우회전하세요');
  assert.equal(text(101), '100미터 앞에서 우회전하세요');
  assert.equal(text(96), '100미터 앞에서 우회전하세요');
  assert.equal(text(94), '90미터 앞에서 우회전하세요');
  assert.equal(instructionText(maneuver(0), 290), '290m 앞에서 우회전하세요');
});

const zigzag = (gap: number, ...rest: Maneuver[]) => route([[0, 0], [600, 0], [600, -gap], [1600, -gap]],
  [maneuver(600, { name: '올림픽로' }), maneuver(600 + gap, { modifier: 'left', name: '송파대로' }), ...rest, arrive(1600 + gap)]);

test('100m 안의 두 회전은 묶어 말하고, 두 번째는 30m 앞에서 한 번 더 말한다', () => {
  assert.deepEqual(said(zigzag(80), 250, [250, 305, 503, 575, 602, 640, 655, 670]), [
    null, '300m 앞에서 우회전한 뒤 바로 좌회전하세요', '100m 앞에서 우회전한 뒤 바로 좌회전하세요', '우회전하세요',
    null, null, '좌회전하세요', null,
  ]);
  assert.deepEqual(said(zigzag(100), 250, [305]), ['300m 앞에서 우회전한 뒤 바로 좌회전하세요']);
  assert.deepEqual(said(zigzag(101), 250, [305, 605]), ['300m 앞에서 올림픽로 방면으로 우회전하세요', '100m 앞에서 송파대로 방면으로 좌회전하세요']);
  assert.deepEqual(said(zigzag(25), 560, [575, 602, 610]), ['우회전하세요', '좌회전하세요', null]);
});

test('묶을 때 갈림길과 유턴도 자연스럽게 잇는다', () => {
  const text = (one: Partial<Maneuver>, two: Partial<Maneuver>) => announceText(maneuver(0, one), 300, maneuver(50, two));
  assert.equal(text({ type: 'fork', modifier: 'left' }, { modifier: 'left' }), '300m 앞에서 왼쪽 길로 간 뒤 바로 좌회전하세요');
  assert.equal(text({ modifier: 'uturn' }, { type: 'fork' }), '300m 앞에서 유턴한 뒤 바로 오른쪽 길로 가세요');
  assert.equal(instructionText(maneuver(0), 290, maneuver(50, { modifier: 'left' })), '290m 앞에서 우회전한 뒤 바로 좌회전하세요');
});

test('세 번째 회전은 묶지 않고 30m 앞에서 한 번만 말한다', () => {
  const three = route([[0, 0], [600, 0], [600, -80], [680, -80], [680, -1000]],
    [maneuver(600), maneuver(680, { modifier: 'left' }), maneuver(760), arrive(1680)]);
  assert.deepEqual(said(three, 250, [305, 503, 575, 655, 690, 735, 745]), [
    '300m 앞에서 우회전한 뒤 바로 좌회전하세요', '100m 앞에서 우회전한 뒤 바로 좌회전하세요', '우회전하세요', '좌회전하세요', null, '우회전하세요', null,
  ]);
  assert.deepEqual([500, 640, 700].map((along) => nextManeuver(three.maneuvers, along, 0)!.then?.along_meters), [680, undefined, undefined]);
});

test('첫 회전 앞뒤로 흔들리거나 건너뛰어도 안내를 반복하지 않는다', () => {
  assert.deepEqual(said(zigzag(80), 480, [503, 590, 603, 596, 604, 595, 652, 646, 655]), [
    '100m 앞에서 우회전한 뒤 바로 좌회전하세요', '우회전하세요', null, null, null, null, '좌회전하세요', null, null,
  ]);
  assert.deepEqual(said(zigzag(80), 410, [605, 595, 655, 648]), [null, null, '좌회전하세요', null]);
  assert.deepEqual(said(zigzag(80), 410, [655, 640, 660]), ['좌회전하세요', null, null]);
});

test('하차 확인 전에는 다음 구간의 회전을 묶지 않는다', () => {
  const legs = route([[0, 0], [600, 0], [600, -300]], [maneuver(500), arrive(550), maneuver(560, { modifier: 'left' }), arrive(900)]);
  assert.deepEqual(said(legs, 150, [205, 403]), ['300m 앞에서 우회전하세요', '100m 앞에서 우회전하세요']);
  assert.equal(nextManeuver(legs.maneuvers, 205, 0)!.then, null);
});

test('다음 안내까지 2km 이상이면 직진 안내를 한 번만 한다', () => {
  const long = (gap: number) => route([[0, 0], [600, 0], [600, -gap - 500]], [maneuver(600), maneuver(600 + gap), arrive(1100 + gap)]);
  assert.deepEqual(said(long(2310), 560, [575, 605, 597, 606, 700, ...Array.from({ length: 9 }, (_, i) => 900 + i * 200), 2605, 2615]),
    ['우회전하세요', '약 2.3km 계속 직진하세요', ...Array(12).fill(null), null, '300m 앞에서 우회전하세요']);
  assert.deepEqual(said(long(1900), 560, [575, 601]), ['우회전하세요', null]);
  const start = route([[0, 0], [2300, 0]], [arrive(2300)]);
  assert.deepEqual(said(start, 0, [5, 10]), ['약 2.3km 계속 직진하세요', null]);
  assert.equal(spokenText('약 2.3km 계속 직진하세요'), '약 2.3킬로미터 계속 직진하세요');
});

test('경로에서 벗어나 있으면 안내를 말하지 않는다', () => {
  const start = route([[0, 0], [2300, 0]], [arrive(2300)]);
  assert.equal(moveGuide(startGuide(), start, here(0, 60)).announce, null);
  assert.equal(moveGuide({ ...startGuide(), along: 350 }, turning, here(350, 60)).announce, null);
});

test('도착은 한 번만 알린다', () => {
  let guide = { ...startGuide(), along: 940 };
  const heard = [960, 969, 971, 980, 1000].map((east) => {
    const moved = moveGuide(guide, straight, here(east, 0), { p1000: '잠실새내역' });
    guide = moved.guide;
    return moved.announce;
  });
  assert.deepEqual(heard, [null, null, '잠실새내역에 도착했습니다', null, null]);
  assert.equal(moveGuide({ ...startGuide(), along: 960 }, straight, here(980, 0), { stop_9: '석촌역' }).announce, '목적지에 도착했습니다');
});

test('도착한 뒤에는 남은 회전을 안내하지 않고 도착만 한 번 알린다', () => {
  const on = route([[0, 0], [985, 0], [985, -15]], [maneuver(985), arrive(1000)]);
  let guide = { ...startGuide(), along: 940 };
  const heard = [here(960, 0), here(971, 0), here(980, 0), here(985, -5), here(985, -15)].map((position) => {
    const moved = moveGuide(guide, on, position);
    guide = moved.guide;
    return moved.announce;
  });
  assert.deepEqual(heard, ['우회전하세요', '목적지에 도착했습니다', null, null, null]);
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

test('지도가 크면 위아래로 긴 경로를 더 크게 보여 준다', () => {
  const line = [at(0, 0), at(200, 3000)];
  const zoom = (height?: number) => overviewCamera(line, 390, height).zoom;
  assert.ok(zoom(560) > zoom() + 1);
  assert.equal(zoom(204), zoom());
});

test('먼저 할 말은 하던 말을 끊고, 새 경로나 다른 안내에 끊기지 않으며, 한 번만 말한다', () => {
  const { log, ends, say } = speaker();
  say('옛 안내', 0);
  say('바뀜', 100, true, true);
  say(null, 200);
  say('좌회전', 300);
  say('다시 찾기', 400, true);
  assert.deepEqual(log, ['멈춤', '옛 안내', '멈춤', '바뀜']);
  ends[1]();
  assert.deepEqual(log.slice(4), ['멈춤', '다시 찾기']);
  ends[2]();
  say(null, 500);
  assert.deepEqual(log.slice(6), ['멈춤']);
});

test('먼저 할 말이 또 오면 바로 바꿔 말하고, 화면을 벗어나면 그 말도 멈춘다', () => {
  const { log, ends, say } = speaker();
  say('바뀜 1', 0, true, true);
  say('좌회전', 100);
  say('바뀜 2', 200, true, true);
  assert.deepEqual(log, ['멈춤', '바뀜 1', '멈춤', '바뀜 2']);
  say('우회전', 300);
  say(null, 400, true);
  ends[1]();
  assert.deepEqual(log.slice(4), ['멈춤']);
});

test('먼저 할 말을 하는 동안 안내가 사라지면 기다리던 회전 안내는 하지 않는다', () => {
  const { log, ends, say } = speaker();
  say('바뀜', 0, true, true);
  say('좌회전', 100);
  say(null, 200);
  ends[0]();
  assert.deepEqual(log, ['멈춤', '바뀜']);
});

test('세모는 진행 방향을 보고, 차가 나아가도 길 위에 그대로 있다', () => {
  const line = [at(0, 0), at(100, 0), at(100, 100)];
  const arrows = arrowsOn(line, 30);
  assert.deepEqual(arrows.map(({ key }) => key), [6, 5, 4, 3, 2, 1]);
  assert.deepEqual(arrows.map(({ heading }) => Math.round(heading)), [90, 90, 90, 0, 0, 0]);
  const later = arrowsOn([at(50, 0), ...line.slice(1)], 30);
  assert.deepEqual(later.map(({ key }) => key), [4, 3, 2, 1]);
  later.forEach((one, i) => {
    near((one.lat - arrows[i + 2].lat) * METERS, 0, 0.1);
    near((one.lng - arrows[i + 2].lng) * METERS, 0, 0.1);
  });
});

test('세모는 긴 경로에서 차에 가까운 것만, 짧은 경로에서는 그리지 않는다', () => {
  assert.equal(arrowsOn([at(0, 0), at(100_000, 0)], 50, 30).length, 30);
  assert.ok(arrowsOn([at(0, 0), at(100_000, 0)], 50, 30)[0].lng < at(51, 0).lng);
  assert.deepEqual(arrowsOn([at(0, 0), at(20, 0)], 30), []);
  assert.deepEqual(arrowsOn([at(0, 0)], 30), []);
  assert.deepEqual(arrowsOn([], 30), []);
});
