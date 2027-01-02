import assert from 'node:assert/strict';
import { beforeEach, mock, test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import { mapHeight, mapStart, overviewCamera } from './map-props.ts';
import { createRide, tripOf } from './ride.ts';
import { carNotice, createRoute, isRouteVisible, pinsOf, remainingText, ridingNote, routeTitle, stopLines, type Route } from './route.ts';

type Answer = any;
const AT = '2026-12-29T13:00:00Z';
const NOW = Date.parse(AT);
const PARTY = { sequence: 3, owner: 'PARTY', name: '선릉역', lat: 37.5, lng: 127.05, status: 'PLANNED', arrive_at: '2026-12-29T13:10:00Z' } as const;
const OTHER = { sequence: 4, owner: 'OTHER', name: null, lat: null, lng: null, status: 'PLANNED', arrive_at: '2026-12-29T13:15:00Z' } as const;
const MINE = { sequence: 6, owner: 'ME', name: '강남역', lat: 37.49, lng: 127.02, status: 'PLANNED', arrive_at: '2026-12-29T13:26:00Z' } as const;

const answer = (patch: object = {}): Route => ({
  trip_id: 'T-1', vehicle_location: { lat: 37.51, lng: 127.07, recorded_at: AT }, stops: [PARTY, OTHER, MINE],
  my_dropoff: { sequence: 6, remaining_distance_meters: 7800, remaining_seconds: 1560 }, polyline: [{ lat: 37.51, lng: 127.07 }, { lat: 37.49, lng: 127.02 }], ...patch,
});

beforeEach(() => {
  mock.timers.reset();
  mock.timers.enable({ apis: ['setTimeout', 'Date'], now: NOW });
});

const settle = async () => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};
const pass = async (ms: number) => {
  for (let left = ms; left > 0; left -= 1000) {
    mock.timers.tick(Math.min(left, 1000));
    await settle();
  }
};

function setup(tripId: string | null = 'T-1') {
  const waiting: { resolve: (data: Answer) => void; reject: (e: unknown) => void }[] = [];
  const at = {
    tripId, asked: [] as string[], rechecks: 0, waits: false, waiting, now: 0 as number | null,
    reply: (() => answer()) as () => Answer,
    recheck: (async () => {}) as () => Promise<unknown>,
  };
  const route = createRoute({
    request: ((_: string, path: string) => {
      at.asked.push(path);
      if (at.waits) return new Promise((resolve, reject) => waiting.push({ resolve, reject }));
      return Promise.resolve().then(at.reply);
    }) as never,
    getTripId: () => at.tripId, recheck: () => { at.rechecks++; return at.recheck(); }, tick: () => at.now ?? Date.now(),
  });
  at.now = null;
  const move = (next: string | null) => {
    at.tripId = next;
    route.follow();
  };
  const fail = (status: number) => () => { throw new ApiError(status, 'X', '실패'); };
  return { at, route, move, fail };
}

async function opened() {
  const all = setup();
  all.route.follow();
  all.route.show(true);
  await settle();
  return all;
}

test('처음에 바로 읽고 10초마다 다시 읽는다', async () => {
  const { at, route } = await opened();
  assert.deepEqual(at.asked, ['/customer/trips/T-1/route']);
  assert.equal(route.get().route?.trip_id, 'T-1');
  await pass(9_000);
  assert.equal(at.asked.length, 1);
  await pass(1_000);
  assert.equal(at.asked.length, 2);
});

test('출발 전, 하차 뒤, 화면이 안 보일 때는 읽지 않고 돌아오면 바로 읽는다', async () => {
  const { at, route, move } = setup(null);
  route.follow();
  route.show(true);
  await pass(30_000);
  assert.equal(at.asked.length, 0);
  move('T-1');
  await settle();
  assert.equal(at.asked.length, 1);
  route.show(false);
  await pass(30_000);
  assert.equal(at.asked.length, 1);
  assert.notEqual(route.get().route, null);
  route.show(true);
  await settle();
  assert.equal(at.asked.length, 2);
  move(null);
  await pass(30_000);
  assert.equal(at.asked.length, 2);
});

test('앞의 조회가 오래 걸려도 겹쳐 읽지 않고, 돌아왔을 때는 끝난 뒤 바로 읽는다', async () => {
  const { at, route } = setup();
  at.waits = true;
  route.follow();
  route.show(true);
  await pass(14_000);
  assert.equal(at.asked.length, 1);
  route.show(false);
  route.show(true);
  await settle();
  assert.equal(at.asked.length, 1);
  at.waiting[0].resolve(answer({ polyline: [] }));
  await settle();
  assert.equal(at.asked.length, 2);
  assert.equal(route.get().route, null);
  at.waiting[1].resolve(answer());
  await settle();
  assert.equal(route.get().route?.polyline.length, 2);
});

test('읽는 동안 내리면 늦게 온 답이 나타나지 않는다', async () => {
  for (const isTold of [true, false]) {
    const { at, route, move } = setup();
    at.waits = true;
    route.follow();
    route.show(true);
    if (isTold) move(null);
    else at.tripId = null;
    at.waiting[0].resolve(answer());
    await settle();
    assert.equal(route.get().route, null, `${isTold}`);
  }
});

test('내리거나 상태를 확인하는 중이면 지도 정보를 바로 지운다', async () => {
  const { route, move } = await opened();
  assert.notEqual(route.get().route, null);
  move(null);
  assert.deepEqual([route.get().route, route.get().isFailed, route.get().isStale], [null, false, false]);
});

test('다른 운행의 답을 쓰지 않는다', async () => {
  const { at, route, move } = await opened();
  at.waits = true;
  await pass(10_000);
  move('T-2');
  assert.equal(route.get().route, null);
  at.waiting[0].resolve(answer({ polyline: [] }));
  await settle();
  assert.equal(route.get().route, null);
  assert.equal(at.asked.at(-1), '/customer/trips/T-2/route');
  at.waiting[1].resolve(answer());
  await settle();
  assert.deepEqual([route.get().route, route.get().isFailed], [null, true]);
});

test('403, 404, 409면 지도 정보를 지우고 운행 상태를 다시 읽는다', async () => {
  for (const status of [403, 404, 409]) {
    const { at, route, fail } = await opened();
    at.reply = fail(status);
    await pass(10_000);
    assert.deepEqual([route.get().route, route.get().isFailed, at.rechecks], [null, false, 1], `${status}`);
  }
});

test('거절되면 상태를 다시 확인할 때까지 이전 배정의 하차지와 시각을 가린다', async () => {
  const stops = [{ sequence: 9, name: '강남역', eta: MINE.arrive_at }];
  const shown = (route: { get: () => any }) => [routeTitle(route.get(), stops), stopLines(route.get(), stops, NOW).length];
  for (const status of [403, 404, 409]) {
    const { at, route, fail } = await opened();
    let done = () => {};
    at.reply = fail(status);
    at.recheck = () => new Promise<void>((resolve) => (done = resolve));
    await pass(10_000);
    assert.deepEqual(shown(route), ['택시에 타고 있어요', 0], `${status}`);
    done();
    await settle();
    assert.deepEqual(shown(route), ['강남역으로 가고 있어요', 1], `${status}`);
  }
});

test('상태를 다시 확인하지 못하면 계속 가리고, 경로를 다시 받으면 보여 준다', async () => {
  const { at, route, fail } = await opened();
  at.reply = fail(403);
  at.recheck = async () => { throw new ApiError(0, 'NETWORK', '끊김'); };
  await pass(10_000);
  assert.equal(route.get().isDenied, true);
  at.reply = fail(0);
  await pass(10_000);
  assert.deepEqual([route.get().isDenied, route.get().isFailed], [true, true]);
  at.reply = () => answer();
  await pass(10_000);
  assert.deepEqual([route.get().isDenied, route.get().route?.trip_id], [false, 'T-1']);
});

test('먼저 거절된 확인이 늦게 끝나도 나중에 거절된 것을 풀지 않는다', async () => {
  const { at, route, fail } = await opened();
  const done: (() => void)[] = [];
  at.reply = fail(403);
  at.recheck = () => new Promise<void>((resolve) => void done.push(resolve));
  await pass(20_000);
  assert.equal(done.length, 2);
  done[0]();
  await settle();
  assert.equal(route.get().isDenied, true);
  done[1]();
  await settle();
  assert.equal(route.get().isDenied, false);
});

test('화면이 보이고 앱이 active일 때만 읽는다', () => {
  assert.equal(isRouteVisible(true, 'active', null), true);
  for (const state of ['inactive', 'background', 'unknown', null, undefined]) assert.equal(isRouteVisible(true, state, null), false, `${state}`);
  assert.equal(isRouteVisible(false, 'active', null), false);
  assert.equal(isRouteVisible(true, 'active', 'share'), false);
});

test('남은 거리와 함께 지금 탄 인원을 보여 준다', () => {
  const people = ['BOARDED', 'ALIGHTED', 'BOARDED', 'NO_SHOW'].map((status) => ({ status })) as never;
  assert.equal(ridingNote({ route: answer(), isStale: false }, { passengers: people } as never), '내 하차까지 7.8km · 26분 남음\n지금 2명이 타고 있어요.');
  assert.equal(ridingNote({ route: null, isStale: false }, { passengers: people } as never), '남은 거리와 시간을 확인하고 있어요\n지금 2명이 타고 있어요.');
});

test('거절된 뒤 상태가 다시 운행 중이 되어도 쉬지 않고 읽지 않는다', async () => {
  const { at, route, move, fail } = setup();
  at.reply = fail(403);
  at.recheck = async () => {
    move(null);
    move('T-1');
  };
  route.follow();
  route.show(true);
  await pass(9_000);
  assert.deepEqual([at.asked.length, at.rechecks], [1, 1]);
  await pass(2_000);
  assert.deepEqual([at.asked.length, at.rechecks], [2, 2]);
});

test('연결이 끊기면 마지막 지도를 남기고 알리며, 60초가 넘으면 남은 시간을 가린다', async () => {
  const { at, route, fail } = await opened();
  at.reply = fail(0);
  await pass(50_000);
  assert.deepEqual([route.get().isFailed, route.get().isStale, route.get().route?.polyline.length], [true, false, 2]);
  await pass(11_000);
  assert.deepEqual([route.get().isStale, route.get().route?.polyline.length], [true, 2]);
  at.reply = () => answer();
  await pass(10_000);
  assert.deepEqual([route.get().isFailed, route.get().isStale], [false, false]);
});

test('답이 오지 않고 멈춰 있어도 60초가 넘으면 가린다', async () => {
  const { at, route } = await opened();
  at.waits = true;
  await pass(61_000);
  assert.equal(route.get().isStale, true);
});

test('오래 숨겼다 돌아오면 새 답이 오기 전에 가린다', async () => {
  const { at, route } = await opened();
  route.show(false);
  at.waits = true;
  at.now = NOW;
  mock.timers.setTime(NOW + 300_000);
  route.show(true);
  assert.equal(route.get().isStale, true);
});

test('처음부터 읽지 못하면 지도 없이 알린다', async () => {
  const { at, route, fail } = setup();
  at.reply = fail(500);
  route.follow();
  route.show(true);
  await settle();
  assert.deepEqual([route.get().route, route.get().isFailed, at.rechecks], [null, true, 0]);
});

test('경로만 빈 답이 오면 예전 경로와 시간을 섞지 않는다', async () => {
  const { at, route } = await opened();
  const empty = { polyline: [], stops: [{ ...MINE, arrive_at: null }], my_dropoff: { sequence: 6, remaining_distance_meters: null, remaining_seconds: null } };
  at.reply = () => answer(empty);
  await pass(10_000);
  assert.deepEqual(route.get().route, answer(empty));
  assert.equal(remainingText(route.get()), '남은 거리와 시간을 확인하고 있어요');
});

const carAt = (lng: number, seconds: number) => ({ vehicle_location: { lat: 37.51, lng, recorded_at: new Date(NOW + seconds * 1000).toISOString() } });
const lngs = (trail: { lng: number }[][]) => trail.map((part) => part.map(({ lng }) => lng));

test('지나온 길은 받은 택시 위치를 순서대로 잇고, 같은 위치나 늦게 온 옛 위치는 잇지 않는다', async () => {
  const { at, route } = setup();
  at.reply = () => answer(carAt(127.07, 0));
  route.follow();
  route.show(true);
  await settle();
  for (const [lng, seconds] of [[127.07, 0], [127.06, 10], [127.08, 5], [127.05, 20]]) {
    at.reply = () => answer(carAt(lng, seconds));
    await pass(10_000);
  }
  at.reply = () => answer({ vehicle_location: null });
  await pass(10_000);
  assert.deepEqual(lngs(route.get().trail), [[127.07, 127.06, 127.05]]);
});

test('한동안 위치를 못 받았으면 그 사이를 선으로 잇지 않는다', async () => {
  const { at, route } = setup();
  at.reply = () => answer(carAt(127.07, 0));
  route.follow();
  route.show(true);
  await settle();
  for (const [lng, seconds] of [[127.06, 10], [127.03, 100], [127.02, 110]]) {
    at.reply = () => answer(carAt(lng, seconds));
    await pass(10_000);
  }
  assert.deepEqual(lngs(route.get().trail), [[127.07, 127.06], [127.03, 127.02]]);
});

test('내리거나 거절되거나 다른 운행이 되면 지나온 길을 지운다', async () => {
  for (const end of ['ALIGHTED', 'DENIED', 'OTHER_TRIP'] as const) {
    const { at, route, move, fail } = await opened();
    assert.equal(route.get().trail.length, 1);
    if (end === 'DENIED') {
      at.reply = fail(403);
      await pass(10_000);
    } else {
      at.reply = fail(500);
      move(end === 'ALIGHTED' ? null : 'T-2');
    }
    assert.deepEqual(route.get().trail, [], end);
  }
});

test('조회만으로 지도를 다시 맞추지 않고 처음 경로와 하차지가 바뀔 때만 맞춘다', async () => {
  const { at, route } = setup();
  const fits = async (patch: object) => {
    at.reply = () => answer(patch);
    await pass(10_000);
    return route.get().fit;
  };
  at.reply = () => answer({ polyline: [] });
  route.follow();
  route.show(true);
  await settle();
  const first = route.get().fit;
  const line = await fits({});
  assert.equal(line, first + 1);
  assert.equal(await fits({ vehicle_location: { lat: 37.505, lng: 127.06, recorded_at: AT } }), line);
  assert.equal(await fits({ polyline: [] }), line);
  assert.equal(await fits({}), line);
  assert.equal(await fits({ stops: [OTHER, MINE] }), line + 1);
  assert.equal(await fits({ stops: [OTHER, { ...MINE, lat: 37.48 }] }), line + 2);
});

test('운행 중이고 내가 탄 것이 확인된 동안에만 읽을 운행이 있다', async () => {
  const current: Answer = { call: { call_id: 'C-1', status: 'BOARDED', state_version: 1 }, trip: { trip_id: 'T-1', status: 'ASSIGNED' }, my_ride: { participant_id: 'P-1', status: 'BOARDED' } };
  const ride = createRide({
    callId: 'C-1',
    request: (async (_: string, path: string) => structuredClone(path.endsWith('/current') ? current : { trip_id: 'T-1', passengers: [], stops: [], vehicle: {} })) as never,
  });
  ride.open();
  assert.equal(tripOf(ride.get()), null);
  await ride.load();
  assert.equal(tripOf(ride.get()), null);
  current.trip.status = 'IN_PROGRESS';
  await ride.load();
  assert.equal(tripOf(ride.get()), 'T-1');
  current.my_ride.status = 'ALIGHTED';
  await ride.load();
  assert.equal(tripOf(ride.get()), null);
});

test('남은 거리와 시간을 적고 모르거나 오래됐으면 0으로 적지 않는다', () => {
  const text = (remaining_distance_meters: number | null, remaining_seconds: number | null, isStale = false) =>
    remainingText({ route: answer({ my_dropoff: { sequence: 6, remaining_distance_meters, remaining_seconds } }), isStale });
  const unknown = '남은 거리와 시간을 확인하고 있어요';
  assert.equal(text(7800, 1560), '내 하차까지 7.8km · 26분 남음');
  assert.equal(text(850, 61), '내 하차까지 850m · 2분 남음');
  assert.equal(text(999.6, 60), '내 하차까지 1.0km · 1분 남음');
  assert.equal(text(0, 0), '내 하차까지 0m · 1분 미만 남음');
  for (const one of [text(null, 60), text(100, null), text(null, null), text(7800, 1560, true), remainingText({ route: null, isStale: false })]) assert.equal(one, unknown);
});

test('제목은 내 하차지 이름이고 경로가 없으면 배정의 하차지를 쓴다', () => {
  const stops = [{ sequence: 1, name: '판교', eta: null }];
  assert.equal(routeTitle({ route: answer(), isDenied: false }, stops), '강남역으로 가고 있어요');
  assert.equal(routeTitle({ route: null, isDenied: false }, stops), '판교로 가고 있어요');
});

test('하차지는 1부터 번호를 매기고 다른 일행의 위치는 적지 않는다', () => {
  const lines = (route: Route | null, isStale = false) => stopLines({ route, isStale, isDenied: false }, [{ sequence: 9, name: '강남역', eta: MINE.arrive_at }], NOW).map(({ mark, title, sub }) => [mark, title, sub]);
  assert.deepEqual(lines(answer()), [
    ['1', '선릉역', '우리 일행 · 22:10 도착 예정'], ['2', '다른 일행 하차', '22:15 도착 예정'], ['3', '강남역', '내 하차지 · 22:26 도착 예정'],
  ]);
  assert.deepEqual(lines(answer({ stops: [{ ...MINE, arrive_at: null }] })), [['1', '강남역', '내 하차지 · 도착 시각을 확인하고 있어요']]);
  assert.deepEqual(lines(answer(), true)[2], ['3', '강남역', '내 하차지 · 도착 시각을 확인하고 있어요']);
  assert.deepEqual(lines(null), [['1', '강남역', '22:26 도착 예정']]);
});

test('하차지의 도착 시각은 믿을 수 있을 때만 따로 준다', () => {
  const times = (route: Route | null, isStale = false) => stopLines({ route, isStale, isDenied: false }, [{ sequence: 9, name: '강남역', eta: MINE.arrive_at }], NOW).map(({ time }) => time);
  assert.deepEqual(times(answer()), ['22:10', '22:15', '22:26']);
  assert.deepEqual(times(answer(), true), ['', '', '']);
  assert.deepEqual(times(answer({ stops: [{ ...MINE, arrive_at: AT }] })), ['']);
  assert.deepEqual(times(null), ['22:26']);
});

test('내 하차지만 내 것으로 표시하고, 경로를 모르면 아무것도 표시하지 않는다', () => {
  const mine = (route: Route | null) => stopLines({ route, isStale: false, isDenied: false }, [{ sequence: 9, name: '강남역', eta: null }], NOW).map(({ isMine }) => isMine);
  assert.deepEqual(mine(answer()), [false, false, true]);
  assert.deepEqual(mine(null), [false]);
});

test('다른 일행의 하차지는 지도에 찍지 않고 번호는 목록과 같다', () => {
  assert.deepEqual(pinsOf(answer()), [
    { lat: PARTY.lat, lng: PARTY.lng, name: '선릉역', order: 1, isMine: false }, { lat: MINE.lat, lng: MINE.lng, name: '강남역', order: 3, isMine: true },
  ]);
  assert.deepEqual(pinsOf(answer({ stops: [{ ...OTHER, lat: 37.4, lng: 127 } as never, MINE] })).map((pin) => pin.name), ['강남역']);
});

test('택시 위치가 없거나 60초가 넘었으면 알린다', () => {
  assert.equal(carNotice(answer(), NOW + 60_000), '');
  assert.equal(carNotice(answer(), NOW + 60_001), '22:00에 확인한 택시 위치예요');
  assert.equal(carNotice(answer({ vehicle_location: null }), NOW), '택시 위치를 확인하고 있어요');
  assert.equal(carNotice(null, NOW), '택시 위치를 확인하고 있어요');
});

test('점이 하나이거나 모두 같거나 없어도 지도가 깨지지 않는다', () => {
  const one = { lat: 37.5, lng: 127 };
  for (const points of [[one], [one, one, one]]) {
    const camera = overviewCamera(points, 390, 204)!;
    assert.ok(Object.values(camera).every(Number.isFinite));
    assert.ok(camera.zoom > 12 && camera.zoom < 18);
  }
  assert.equal(overviewCamera([], 390, 204), null);
  assert.ok(overviewCamera([one, { lat: 37.4, lng: 127.2 }], 390, 204)!.zoom < overviewCamera([one], 390, 204)!.zoom);
});

test('화면을 숨기면 만료 타이머도 멈춰서 숨은 동안 상태를 바꾸지 않는다', async () => {
  const { route } = await opened();
  let changes = 0;
  route.subscribe(() => void changes++);
  route.show(false);
  await pass(120_000);
  assert.deepEqual([changes, route.get().isStale], [0, false]);
  route.show(true);
  assert.equal(route.get().isStale, true);
});

test('숨겼다 돌아온 뒤 계속 못 읽으면 마지막으로 읽은 때부터 60초에 오래된 것으로 바뀐다', async () => {
  const { at, route, fail } = await opened();
  route.show(false);
  await pass(30_000);
  at.reply = fail(0);
  route.show(true);
  await pass(29_000);
  assert.equal(route.get().isStale, false);
  await pass(2_000);
  assert.equal(route.get().isStale, true);
});

test('숨은 동안 상태 확인이 끝나면, 돌아와서 경로를 못 읽어도 확인된 하차지를 보여 준다', async () => {
  const { at, route, fail } = await opened();
  let done = () => {};
  at.reply = fail(403);
  at.recheck = () => new Promise<void>((resolve) => (done = resolve));
  await pass(10_000);
  route.show(false);
  done();
  await settle();
  at.reply = fail(0);
  route.show(true);
  await settle();
  assert.deepEqual([route.get().isDenied, route.get().isFailed], [false, true]);
});

test('지도는 처음에 화면의 58%쯤이고, 끌면 가장 작은 높이와 시트가 조금 남는 높이 사이에서만 바뀐다', () => {
  assert.equal(Math.round(mapHeight(null, 844)), 492);
  assert.deepEqual([100, 204, 350, 900].map((height) => mapHeight(height, 700)), [204, 204, 350, 540]);
  assert.equal(mapHeight(350, 0), 204);
  assert.deepEqual([100, 350, 900].map((height) => mapHeight(height, 700, 280)), [280, 350, 540]);
  assert.deepEqual([null, 0].map((height) => mapHeight(height, 640, 600)), [480, 480]);
  assert.equal(mapHeight(0, 700, 150), 204);
  assert.deepEqual([null, 0, 900].map((height) => mapHeight(height, 300)), [140, 100, 140]);
});

test('장소를 고르기 전 지도는 지금 위치를 보여 주고, 위치를 모르거나 지도가 없는 나라면 잠실종합운동장을 보여 준다', () => {
  const here = { lat: 35.1796, lng: 129.0756 };
  assert.deepEqual(mapStart(here), here);
  const stadium = mapStart(null);
  assert.deepEqual([stadium.lat.toFixed(2), stadium.lng.toFixed(2)], ['37.52', '127.07']);
  assert.deepEqual(mapStart({ lat: 37.7858, lng: -122.4064 }), stadium);
});

test('지도를 그릴 높이가 없으면 경로를 맞추지 않는다', () => {
  const points = [{ lat: 37.5, lng: 127.05 }, { lat: 37.55, lng: 127.051 }];
  assert.deepEqual([18, 0, -20].map((height) => overviewCamera(points, 360, height)), [null, null, null]);
  assert.ok(Number.isFinite(overviewCamera(points, 360, 19)?.zoom));
});

test('지도가 높으면 같은 경로를 더 크게 보여 준다', () => {
  const points = [{ lat: 37.5, lng: 127.05 }, { lat: 37.55, lng: 127.051 }];
  assert.ok(overviewCamera(points, 390, 500)!.zoom > overviewCamera(points, 390, 204)!.zoom);
});
