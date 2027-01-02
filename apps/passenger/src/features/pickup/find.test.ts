import assert from 'node:assert/strict';
import { test } from 'node:test';

import { cardOf, crossingOf, findNext, headingOf, isSure, NO_CROSSING, nextCrossing, noteOf, pollMs, routeAhead, turnWords, type FindInput, type Guidance } from './find.ts';

const NOW = 1_800_000_000_000;
const M = 1 / 111_195;
const at = (east: number, north: number) => ({ lat: 37.5 + north * M, lng: 127 + (east * M) / Math.cos((37.5 * Math.PI) / 180) });
const PICKUP = at(0, 0);
const me = (east: number, north: number, over = {}) => ({ ...at(east, north), accuracy: 5, at: NOW, ...over });
const input = (over: Partial<FindInput> = {}): FindInput => ({
  isHidden: false, fix: me(0, -100), heading: 0, pickup: PICKUP, line: [], crossing: null, isArrived: false, car: null, isCarLate: false, now: NOW, ...over,
});
const find = (over: Partial<FindInput> = {}, last: Guidance | null = null) => findNext(input(over), last);
const kind = (over: Partial<FindInput> = {}, last: Guidance | null = null) => find(over, last)?.kind ?? null;
const arrow = (found: Guidance | null) => (found && 'turn' in found ? found.turn : undefined);
const near = (actual: number | null | undefined, wanted: number, gap = 0.5) => assert.ok(typeof actual === 'number' && Math.abs(actual - wanted) < gap, `${actual} ≠ ${wanted}`);
const WAIT = { kind: 'WAIT' } as const;
const CAR_NEAR = { kind: 'CAR_NEAR' } as const;

test('여덟 가지 안내를 정한다', () => {
  const car = at(0, -40);
  const cases: [string, Partial<FindInput>, string | null][] = [
    ['막힘', { isHidden: true }, null],
    ['내 위치 없음', { fix: null }, 'LOCATING'],
    ['건너편', { crossing: at(0, -60) }, 'CROSS'],
    ['승차 지점', { fix: me(0, -20) }, 'WAIT'],
    ['가는 중', {}, 'WALK'],
    ['차 위치 늦음', { isArrived: true, car, isCarLate: true }, 'CAR_LATE'],
    ['차 위치 없음', { isArrived: true }, 'CAR_LATE'],
    ['차 바로 근처', { isArrived: true, car: at(0, -90) }, 'CAR_NEAR'],
    ['차 쪽으로', { isArrived: true, car }, 'CAR'],
  ];
  for (const [name, over, wanted] of cases) assert.equal(kind(over), wanted, name);
});

test('여러 조건이 겹치면 앞의 안내가 이긴다', () => {
  const all = { isHidden: true, fix: null, crossing: at(0, -10), isArrived: true, car: null };
  assert.equal(kind(all), null);
  assert.equal(kind({ ...all, isHidden: false }), 'LOCATING');
  assert.equal(kind({ ...all, isHidden: false, fix: me(0, -20) }), 'CROSS');
  assert.equal(kind({ isArrived: false, fix: me(0, -20), crossing: at(0, -10) }), 'CROSS');
  assert.equal(kind({ isArrived: true, fix: me(0, -20), car: null }), 'CAR_LATE');
  assert.equal(kind({ isArrived: true, fix: me(0, -20), car: at(0, -19), isCarLate: true }), 'CAR_LATE');
});

test('내 위치가 10초를 넘었거나 오차가 50m보다 크면 믿지 않는다', () => {
  const cases: [object, string][] = [[{ at: NOW - 10_000 }, 'WALK'], [{ at: NOW - 10_001 }, 'LOCATING'], [{ accuracy: 50 }, 'WALK'], [{ accuracy: 50.1 }, 'LOCATING'], [{ accuracy: null }, 'LOCATING']];
  for (const [over, wanted] of cases) {
    assert.equal(kind({ fix: me(0, -100, over) }), wanted, JSON.stringify(over));
    assert.equal(isSure(me(0, -100, over), NOW), wanted === 'WALK', JSON.stringify(over));
  }
  assert.equal(isSure(null, NOW), false);
});

test('경계 거리에서 안내를 바꾸고, 한 번 바뀐 안내는 더 멀어져야 풀린다', () => {
  const wait = (m: number, last: Guidance | null = null) => kind({ fix: me(0, -m) }, last);
  assert.deepEqual([wait(24.9), wait(25.1), wait(39.9, WAIT), wait(40.1, WAIT)], ['WAIT', 'WALK', 'WAIT', 'WALK']);
  const car = (m: number, last: Guidance | null = null) => kind({ isArrived: true, car: at(0, -100 + m) }, last);
  assert.deepEqual([car(19.9), car(20.1), car(29.9, CAR_NEAR), car(30.1, CAR_NEAR)], ['CAR_NEAR', 'CAR', 'CAR_NEAR', 'CAR']);
  const cross = (m: number) => kind({ crossing: at(0, -100 + m) });
  assert.deepEqual([cross(59.9), cross(60.1)], ['CROSS', 'WALK']);
  assert.deepEqual([wait(39, CAR_NEAR), car(29, WAIT)], ['WALK', 'CAR']);
  const far = (m: number) => find({ fix: me(0, -m) });
  assert.deepEqual([far(999.5), far(1000.5)].map((g) => g?.kind === 'WALK' && g.isFar), [false, true]);
  assert.equal(arrow(far(1000.5)), null);
});

test('화살표는 휴대폰이 보는 쪽에서 돌릴 각도이고, 359도와 1도 사이에서도 이어진다', () => {
  const cases: [number, [number, number], number][] = [[359, [0, 1], 1], [1, [0, 1], -1], [0, [1, 0], 90], [0, [-1, 0], -90], [90, [0, 1], -90], [270, [0, 1], 90], [350, [1, 0], 100], [180, [0, 1], 180]];
  for (const [heading, [east, north], turn] of cases) {
    const found = arrow(find({ fix: me(-east * 100, -north * 100), heading }));
    near(Math.abs(turn) === 180 ? Math.abs(found ?? 0) : found, turn);
    near(Math.abs(turn) === 180 ? Math.abs(arrow(find({ isArrived: true, fix: me(0, 0), car: at(east * 100, north * 100), heading })) ?? 0) : arrow(find({ isArrived: true, fix: me(0, 0), car: at(east * 100, north * 100), heading })), turn);
  }
});

test('방향을 모르면 화살표 없이 거리만 준다', () => {
  for (const found of [find({ heading: null }), find({ heading: null, isArrived: true, car: at(0, 0) })]) {
    assert.equal(arrow(found), null);
    near(found && 'meters' in found ? found.meters : null, 100);
  }
});

test('방향 말은 경계까지 포함하고 왼쪽과 오른쪽이 바뀌지 않는다', () => {
  const words: [number, string][] = [[0, '그대로 앞으로'], [20, '그대로 앞으로'], [20.1, '오른쪽 앞으로'], [70, '오른쪽 앞으로'], [70.1, '오른쪽으로'], [110, '오른쪽으로'], [110.1, '오른쪽 뒤로'], [160, '오른쪽 뒤로'], [160.1, '뒤로'], [180, '뒤로']];
  for (const [turn, text] of words) {
    assert.equal(turnWords(turn), text);
    assert.equal(turnWords(-turn), text.replace('오른쪽', '왼쪽'));
  }
});

test('정확도가 0이거나 값이 -1이면 방향을 모르고, 북서쪽의 음수는 바로잡는다', () => {
  const cases: [number, number, number | null][] = [[90, 3, 90], [0, 1, 0], [-1, 3, null], [90, 0, null], [-5.5, 3, 354.5], [360, 2, 0], [NaN, 3, null]];
  for (const [trueHeading, accuracy, wanted] of cases) assert.equal(headingOf({ trueHeading, accuracy }), wanted);
});

test('걷는 길이 있으면 길을 따라 25m 앞을 가리키고 길을 따라 잰다', () => {
  const corner = [at(-100, -100), at(0, -100), PICKUP];
  const middle = find({ fix: me(-50, -100), line: corner });
  near(arrow(middle), 90);
  near(middle && 'meters' in middle ? middle.meters : null, 150);
  const turning = find({ fix: me(-10, -100), line: corner });
  near(arrow(turning), (Math.atan2(10, 15) * 180) / Math.PI);
  near(turning && 'meters' in turning ? turning.meters : null, 110);
  const off = routeAhead(me(-50, -110), corner, PICKUP);
  near(off.meters, 160);
});

test('길에서 떨어져 있으면 길까지 가는 거리도 더한다', () => {
  near(routeAhead(at(100, 0), [PICKUP, PICKUP], PICKUP).meters, 100);
  near(routeAhead(at(100, -50), [at(0, -50), PICKUP], PICKUP).meters, 150);
});

test('길 끝이 25m보다 가까우면 승차 지점을, 길이 없으면 승차 지점 쪽을 곧게 가리킨다', () => {
  const end = routeAhead(at(0, -20), [at(0, -100), at(0, -5)], PICKUP);
  assert.deepEqual(end.target, PICKUP);
  near(end.meters, 20);
  for (const line of [[], [at(5, 5)]]) {
    const straight = routeAhead(at(-30, -40), line, PICKUP);
    assert.deepEqual(straight.target, PICKUP);
    near(straight.meters, 50);
  }
});

test('길을 돌아가면 직선으로 가까워도 길을 따라 잰 거리로 1km를 정한다', () => {
  const found = find({ fix: me(0, -100), line: [at(0, -100), at(600, -100), at(600, 0), PICKUP] });
  assert.equal(found?.kind === 'WALK' && found.isFar, true);
});

test('횡단보도까지는 걷는 길을 따라 재고, 지나쳤으면 0이다', () => {
  const line = [at(-100, -100), at(0, -100), PICKUP];
  const meters = (east: number, north: number) => {
    const found = find({ fix: me(east, north), line, crossing: at(0, -80) });
    return found?.kind === 'CROSS' ? found.meters : null;
  };
  near(meters(-30, -100), 50);
  near(meters(0, -70), 0);
  assert.equal(meters(-50, -100), null);
});

test('횡단보도는 오차가 20m 이하이고 두 응답이 이어서 줄 때만 켜고, 두 번 이어서 없으면 끈다', () => {
  const [yes, no] = [{ ...at(0, -60), meters: 40 }, null];
  const run = (answers: [unknown, number | null][]) => answers.reduce((was, [crossing, accuracy]) => nextCrossing(was, { crossing }, accuracy), NO_CROSSING).place;
  assert.equal(run([[yes, 5]]), null);
  assert.deepEqual(run([[yes, 5], [yes, 20]]), yes);
  assert.equal(run([[yes, 5], [yes, 20.1]]), null);
  assert.equal(run([[yes, 5], [yes, null]]), null);
  assert.deepEqual(run([[yes, 5], [yes, 30], [yes, 10]]), yes);
  assert.equal(run([[yes, 5], [no, 5], [yes, 5]]), null);
  assert.deepEqual(run([[yes, 5], [yes, 5], [no, 5]]), yes);
  assert.deepEqual(run([[yes, 5], [yes, 5], [no, 5], [yes, 5], [no, 5]]), yes);
  assert.equal(run([[yes, 5], [yes, 5], [no, 5], [no, 5]]), null);
  const moved = { ...at(0, -50), meters: 50 };
  assert.deepEqual(run([[yes, 5], [yes, 5], [moved, 40]]), moved);
});

test('같은 응답은 두 번 세지 않는다', () => {
  const answer = { crossing: { ...at(0, -60), meters: 40 } };
  const once = nextCrossing(NO_CROSSING, answer, 5);
  assert.equal(nextCrossing(once, answer, 5), once);
  assert.equal(nextCrossing(once, null, 5), once);
});

test('crossing이 없거나 이상하면 없는 것으로 본다', () => {
  const good = { lat: 37.5, lng: 127, meters: 40 };
  assert.deepEqual(crossingOf({ crossing: good }), good);
  for (const crossing of [undefined, null, 'x', 1, [], {}, { ...good, lat: 91 }, { ...good, lng: 181 }, { ...good, lat: '37' }, { ...good, lng: NaN }, { ...good, meters: -1 }, { ...good, meters: NaN }, { ...good, meters: null }]) assert.equal(crossingOf({ crossing }), null, JSON.stringify(crossing));
  assert.equal(crossingOf({}), null);
});

test('도착 전에는 어떤 입력에서도 차 쪽 안내가 나오지 않는다', () => {
  const kinds = new Set<string | null>();
  for (const isHidden of [true, false]) for (const fix of [null, me(0, 0), me(0, -30), me(0, -100), me(0, -1500), me(0, -100, { accuracy: 99 })])
    for (const heading of [null, 0, 359]) for (const line of [[], [at(0, -100), PICKUP]]) for (const crossing of [null, at(0, -90)])
      for (const car of [null, at(0, -95), at(50, -50)]) for (const isCarLate of [true, false]) for (const last of [null, WAIT, CAR_NEAR]) kinds.add(kind({ isHidden, fix, heading, line, crossing, car, isCarLate }, last));
  assert.deepEqual([...kinds].sort(), ['CROSS', 'LOCATING', 'WAIT', 'WALK', null].sort());
});

test('카드의 제목과 설명', () => {
  const about = { walkSeconds: 110, carSeconds: 50, isDenied: false };
  const cases: [Guidance, string, string][] = [
    [{ kind: 'LOCATING' }, '내 위치를 찾고 있어요', '잠시만 기다려 주세요'],
    [{ kind: 'CROSS', meters: 41 }, '길을 건너가세요', '40m 앞 횡단보도를 이용하세요'],
    [{ kind: 'CROSS', meters: 3 }, '길을 건너가세요', '바로 앞 횡단보도를 이용하세요'],
    [{ kind: 'WAIT' }, '여기서 기다리세요', '차가 오고 있어요 · 약 1분'],
    [{ kind: 'WALK', meters: 82, turn: 45, isFar: false }, '오른쪽 앞으로 80m', '승차 지점까지 걸어서 약 2분'],
    [{ kind: 'WALK', meters: 82, turn: null, isFar: false }, '승차 지점까지 80m', '방향을 확인하고 있어요'],
    [{ kind: 'WALK', meters: 1230, turn: null, isFar: true }, '승차 지점까지 1.2km', '걸어서 약 2분'],
    [{ kind: 'CAR_LATE' }, '잠시 기다려 주세요', '차량 위치가 늦어지고 있어요'],
    [{ kind: 'CAR_NEAR' }, '바로 근처예요', '차량 번호를 확인하세요'],
    [{ kind: 'CAR', meters: 60, turn: 45 }, '오른쪽 앞으로 60m', '차가 도착했어요'],
    [{ kind: 'CAR', meters: 35, turn: -3 }, '그대로 앞으로 35m', '잘 가고 있어요'],
    [{ kind: 'CAR', meters: 60, turn: null }, '차까지 60m', '방향을 확인하고 있어요'],
  ];
  for (const [guidance, title, sub] of cases) assert.deepEqual(cardOf(guidance, about), { title, sub });
  const unknown = { walkSeconds: null, carSeconds: null, isDenied: false };
  assert.equal(cardOf({ kind: 'WAIT' }, unknown).sub, '차가 오고 있어요');
  assert.equal(cardOf({ kind: 'WALK', meters: 82, turn: 0, isFar: false }, unknown).sub, '승차 지점으로 가는 길이에요');
  assert.equal(cardOf({ kind: 'WALK', meters: 1230, turn: null, isFar: true }, unknown).sub, '승차 지점으로 가는 길이에요');
  assert.deepEqual(cardOf({ kind: 'LOCATING' }, { ...about, isDenied: true }), { title: '내 위치를 볼 수 없어요', sub: '위치를 허용하면 길을 알려 드려요' });
});

test('건너갈 때는 신호를, 걸어갈 때는 횡단보도를 늘 함께 알린다', () => {
  assert.equal(noteOf({ kind: 'CROSS', meters: 40 }, null)?.title, '신호를 확인하고 건너세요.');
  const texts = [
    noteOf({ kind: 'WALK', meters: 80, turn: 0, isFar: false }, 200), noteOf({ kind: 'WALK', meters: 80, turn: null, isFar: false }, null),
    noteOf({ kind: 'WALK', meters: 1500, turn: null, isFar: true }, null), noteOf({ kind: 'CAR', meters: 60, turn: 0 }, null),
  ].map((note) => `${note?.title} ${note?.body}`);
  for (const text of texts) assert.match(text, /길을 건널 때는 횡단보도를 이용하세요\./);
  assert.match(texts[0], /차가 오고 있어요 · 약 4분 뒤 도착/);
  for (const guidance of [{ kind: 'WALK', meters: 80, turn: null, isFar: false }, { kind: 'CAR', meters: 80, turn: null }] as Guidance[]) assert.equal(noteOf(guidance, null)?.title, '휴대폰을 8자 모양으로 움직여 주세요.');
  assert.doesNotMatch(texts[2], /8자/);
});

test('승차 지점 200m나 횡단보도 100m 안이면 5초마다, 그 밖에는 10초마다 묻는다', () => {
  const cases: [[number, number] | null, ReturnType<typeof at> | null, number][] = [[null, null, 10_000], [[0, -199], null, 5000], [[0, -201], null, 10_000], [[0, -500], at(0, -401), 5000], [[0, -500], at(0, -399), 10_000]];
  for (const [here, crossing, wanted] of cases) assert.equal(pollMs(here && at(...here), PICKUP, crossing), wanted);
});
