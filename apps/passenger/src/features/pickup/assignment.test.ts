import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError, createApi } from '../../../../packages/shared/src/api.ts';
import { createAssignment, watchOf, type Detail, type Summary } from './assignment.ts';

const CALL = 'C-1042';
const fail = (status: number, code = 'X') => new ApiError(status, code, '실패');
const event = (type: string, state_version: number, data: object, scope_id = CALL) => ({ event_id: `${type}/${scope_id}/${state_version}`, type, occurred_at: '2026-12-24T13:05:00Z', scope: 'CALL', scope_id, state_version, data });
const canceled = (version: number, trip_id = 'T-1') => event('dispatch.canceled', version, { trip_id });
const assigned = (version: number, trip_id: string, proposal_id = 'PR-5') => event('dispatch.assigned', version, { trip_id, proposal_id });

/** 배차 요약(#84)은 dev의 모양, 배정 상세(P2)는 아직 dev에 없어 02 작업본의 모양이다. */
function setup() {
  const summary: Summary = {
    call_id: CALL, call_status: 'CONFIRMED', dispatch_status: 'ASSIGNED', state_version: 7, proposal: { proposal_id: 'PR-5', status: 'CONFIRMED' },
    trip: { trip_id: 'T-1', status: 'ASSIGNED', pickup_at: '2026-12-24T13:15:00Z', entrance: '동문', driver: { name: '김도현' }, vehicle: { plate_number: '서울 32바 4829', model: '쏘나타', color: '파란색' } },
  };
  const detail: Detail = {
    call_id: CALL, call_status: 'CONFIRMED', state_version: 7, trip_id: 'T-1', proposal_id: 'PR-5', trip_status: 'ASSIGNED', pickup: { pickup_zone_id: 'B', name: 'B구역', bay_id: 'B-3', bay_name: '3번 칸' }, party_pin: '0427',
    pickup_at: '2026-12-24T13:15:00Z', boarding_deadline_at: null, driver: { display_name: '김**' }, vehicle: { plate_number: '서울 32바 4829', model: '쏘나타', color: '파란색' }, stops: [{ sequence: 2, name: '송파구 문정동', eta: null }],
  };
  /** 배정이 풀린 뒤 확인하는 current와 호출 상세. */
  const callOf = (state_version: number, status: string) => ({ call_id: CALL, mode: 'EXTERNAL_POOL', status, state_version, trip_id: null, end_reason: null });
  const currentOf = (state_version: number, status: string) => ({ call: callOf(state_version, status), active_proposal: null, trip: null, my_ride: null, server_time: '2026-12-24T13:06:00Z' });
  const server = { summary, detail, call: callOf(7, 'CONFIRMED') as object, current: null as object | null, paths: [] as string[], reads: 0, onGet: (async () => {}) as (path: string) => Promise<void>,
    left: null as { tripId: string; version: number } | null }; // 재탐색을 접수했거나 결과를 모르는 운행
  const store = createAssignment({
    callId: CALL,
    leftOf: () => server.left,
    request: (async (_: string, path: string) => {
      server.reads++;
      server.paths.push(path);
      const answers: Record<string, unknown> = { [`/customer/calls/${CALL}/dispatch`]: server.summary, [`/customer/calls/${CALL}`]: server.call, '/customer/calls/current': server.current };
      const answer = structuredClone(path in answers ? answers[path] : server.detail);
      await server.onGet(path);
      return answer;
    }) as never,
  });
  store.open();
  /** 요약과 상세를 함께 바꾼다. */
  const move = (version: number, trip_id = 'T-1', plate_number = '서울 32바 4829', proposal_id = 'PR-5') => {
    server.summary = { ...server.summary, state_version: version, proposal: { proposal_id, status: 'CONFIRMED' }, trip: { ...server.summary.trip!, trip_id, vehicle: { ...server.summary.trip!.vehicle, plate_number } } };
    server.detail = { ...server.detail, state_version: version, trip_id, proposal_id, vehicle: { ...server.detail.vehicle, plate_number } };
  };
  const search = (version: number) => {
    server.summary = { ...server.summary, call_status: 'REQUESTED', dispatch_status: 'SEARCHING', state_version: version, trip: null };
    server.call = callOf(version, 'REQUESTED');
    server.current = currentOf(version, 'REQUESTED');
  };
  const breakOn = (part: string, e: unknown) => void (server.onGet = async (path) => {
    if (path.endsWith(part)) throw e;
  });
  /** 배정된 호출의 상세와 current. */
  const rideOf = (version: number, trip_id: string) => ({
    call: { ...callOf(version, 'CONFIRMED'), trip_id },
    current: { ...currentOf(version, 'CONFIRMED'), trip: { trip_id, status: 'ASSIGNED' }, my_ride: { participant_id: 'P-1', status: 'WAITING' } },
  });
  return { server, store, move, search, breakOn, callOf, currentOf, rideOf, trip: () => store.get().trip?.trip_id ?? null };
}

test('평점·출발 권장·도착 예상은 상세가 준 값만 보여 주고 다시 읽을 때마다 바뀐다', async () => {
  const { server, store } = setup();
  const shown = () => {
    const { trip } = store.get();
    return [trip?.driver_rating, trip?.leave_at, trip?.driver_eta_seconds];
  };
  server.detail = { ...server.detail, driver: { display_name: '김**', rating: 4.7 }, leave_at: '2026-12-24T13:08:00Z', driver_eta_seconds: 420 };
  await store.load();
  assert.deepEqual(shown(), [4.7, '2026-12-24T13:08:00Z', 420]);
  server.detail = { ...server.detail, driver: { display_name: '김**', rating: null }, leave_at: null, driver_eta_seconds: null };
  await store.load();
  assert.deepEqual(shown(), [null, null, null]);
});

test('요약과 상세가 같은 배정이면 차량·칸·시각·내 하차를 보여 준다', async () => {
  const { store } = setup();
  await store.load();
  const { stage, trip } = store.get();
  assert.equal(stage, 'ASSIGNED');
  assert.deepEqual([trip?.trip_id, trip?.vehicle.plate_number, trip?.pickup?.bay_id, trip?.driver_name, trip?.stops.length], ['T-1', '서울 32바 4829', 'B-3', '김**', 1]);
});

test('첫 일행이 타기 전에도 기사에게 말할 일행 PIN과 칸 이름을 준다', async () => {
  const { server, store } = setup();
  await store.load();
  assert.deepEqual([store.get().trip?.party_pin, store.get().trip?.pickup?.bay_name], ['0427', '3번 칸']);
  server.onGet = async (path) => {
    if (path.endsWith('/assignment')) throw fail(403);
  };
  await store.load();
  assert.equal(store.get().trip, null);
});

test('탐색·대표 동의·기사 탐색 중이거나 끝난 호출이면 배정을 보이지 않고 배정 상세도 조회하지 않는다', async () => {
  for (const [dispatch_status, call_status] of [
    ['SEARCHING', 'REQUESTED'], ['WAITING_REPRESENTATIVES', 'PROVISIONAL'], ['WAITING_DRIVER', 'PROVISIONAL'], ['CONFIRMING', 'PROVISIONAL'], ['ENDED', 'CANCELED'],
  ]) {
    const { server, store, callOf, currentOf, trip } = setup();
    server.summary = { ...server.summary, call_status, dispatch_status, trip: null };
    server.call = callOf(7, call_status);
    server.current = dispatch_status === 'ENDED' ? null : currentOf(7, call_status);
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['NONE', null], dispatch_status);
    assert.deepEqual([...server.paths].sort(), [`/customer/calls/${CALL}`, `/customer/calls/${CALL}/dispatch`, '/customer/calls/current'], dispatch_status);
  }
});

test('앱을 다시 켠 첫 미배정도 current와 호출 상세가 맞아야 돌아가고, 한 번만 돌아간다', async () => {
  const old = { trip_id: 'T-1', status: 'ASSIGNED' };
  const { callOf, currentOf } = setup();
  for (const [call, current] of [
    [callOf(8, 'REQUESTED'), null], [callOf(8, 'REQUESTED'), currentOf(7, 'REQUESTED')], [callOf(9, 'REQUESTED'), currentOf(9, 'REQUESTED')],
    [{ ...callOf(8, 'REQUESTED'), call_id: 'C-9' }, currentOf(8, 'REQUESTED')], [callOf(8, 'REQUESTED'), { ...currentOf(8, 'REQUESTED'), trip: old }],
    [{ ...callOf(8, 'REQUESTED'), trip_id: 'T-1' }, currentOf(8, 'REQUESTED')],
  ] as const) {
    const { server, store, search, trip } = setup();
    const stages: string[] = [];
    store.subscribe(() => {
      if (stages.at(-1) !== store.get().stage) stages.push(store.get().stage);
    });
    search(8);
    server.call = call;
    server.current = current;
    await store.load();
    assert.deepEqual([store.get().stage, trip(), !!store.get().error], ['CHECKING', null, true], JSON.stringify([call, current]));
    search(9);
    await store.load();
    server.reads = 0;
    await store.load();
    assert.deepEqual([stages, server.reads], [['CHECKING', 'NONE'], 1]);
  }
});

test('재탐색을 접수했거나 결과를 모르면 조회가 실패하거나 옛 배정이 와도 이전 차량을 보이지 않는다', async () => {
  const { server, store, move, breakOn, trip } = setup();
  await store.load();
  assert.equal(store.get().trip?.state_version, 7);
  server.left = { tripId: 'T-1', version: 7 };
  breakOn('/dispatch', fail(503));
  const failed = store.load();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], '첫 요청의 답을 기다리지 않고 숨긴다');
  await failed;
  assert.deepEqual([store.get().stage, trip(), store.get().error], ['CHECKING', null, '실패']);
  breakOn('/nothing', null);
  for (const version of [7, 8]) {
    move(version);
    server.paths = [];
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], String(version));
    assert.ok(server.paths.every((path) => path.endsWith('/dispatch')), '이전 운행의 상세는 읽지 않는다');
  }
  store.onEvent(assigned(8, 'T-1'));
  await store.settled();
  assert.equal(trip(), null);
  server.left = null; // 저장되지 않은 것을 확인했다
  await store.load();
  assert.deepEqual([store.get().stage, trip(), store.get().trip?.state_version], ['ASSIGNED', 'T-1', 8]);
});

test('재탐색을 보내기 전에 시작한 조회가 늦게 와도 이전 차량을 다시 열지 않는다', async () => {
  const { server, store, trip } = setup();
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  server.onGet = async (path) => {
    if (path.endsWith('/assignment')) await gate;
  };
  const seen: (string | null)[] = [];
  store.subscribe(() => seen.push(trip()));
  const slow = store.load();
  await new Promise((resolve) => setImmediate(resolve));
  server.left = { tripId: 'T-1', version: 7 };
  release();
  await slow;
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
  assert.ok(seen.every((id) => id === null));
});

test('재탐색 뒤에는 버전이 오르고 이전 운행에서 빠진 것을 확인해야 호출 화면으로 돌아간다', async () => {
  const { server, store, search, trip } = setup();
  await store.load();
  search(8);
  server.left = { tripId: 'T-1', version: 8 };
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
  server.left = { tripId: 'T-1', version: 7 };
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['NONE', null]);
});

test('재탐색 뒤의 새 배정은 호출 상세와 current까지 같은 새 운행일 때만 보이고, 보인 뒤에는 더 묻지 않는다', async () => {
  const good = setup().rideOf(9, 'T-2');
  const old = setup().rideOf(9, 'T-1');
  for (const wrong of [
    { current: null }, { current: setup().rideOf(8, 'T-2').current }, { current: old.current }, { call: old.call }, old,
    { current: { ...good.current, my_ride: null } }, { current: { ...good.current, trip: null } }, { call: { ...good.call, call_id: 'C-9' } },
  ]) {
    const { server, store, move, trip } = setup();
    await store.load();
    server.left = { tripId: 'T-1', version: 7 };
    move(9, 'T-2', '서울 11가 1111', 'PR-9');
    Object.assign(server, good, wrong);
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], JSON.stringify(wrong));
    Object.assign(server, good);
    await store.load();
    assert.deepEqual([store.get().stage, trip(), store.get().trip?.state_version], ['ASSIGNED', 'T-2', 9]);
    server.paths = [];
    await store.load();
    assert.deepEqual([trip(), server.paths.includes('/customer/calls/current')], ['T-2', false]);
  }
  const { server, store, move, rideOf, trip } = setup();
  server.left = { tripId: 'T-1', version: 7 };
  move(7, 'T-2', '서울 11가 1111', 'PR-9');
  Object.assign(server, rideOf(7, 'T-2'));
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], '보낸 때보다 새롭지 않은 배정은 믿지 않는다');
});

test('탑승했거나 운행 중이면 승차 전 안내를 다시 열지 않는다', async () => {
  for (const [call_status, status] of [['BOARDED', 'ASSIGNED'], ['CONFIRMED', 'IN_PROGRESS'], ['BOARDED', 'IN_PROGRESS']]) {
    const { server, store, trip } = setup();
    await store.load();
    server.summary = { ...server.summary, call_status, state_version: 8, trip: { ...server.summary.trip!, status } };
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['RIDING', null]);
  }
});

test('호출·운행·제안·상태·차량·승차 시각이 하나라도 다르면 보류하고, 맞으면 다시 보여 준다', async () => {
  const wrong: Partial<Detail>[] = [
    { call_id: 'C-9' }, { trip_id: 'T-2' }, { proposal_id: 'PR-9' }, { state_version: 6 }, { call_status: 'BOARDED' }, { trip_status: 'IN_PROGRESS' }, { pickup_at: '2026-12-24T13:20:00Z' },
    { vehicle: { plate_number: '다른 차', model: null, color: null } },
  ];
  for (const change of wrong) {
    const { server, store, trip } = setup();
    await store.load();
    const right = server.detail;
    server.detail = { ...right, ...change };
    await store.load();
    assert.deepEqual([store.get().stage, trip(), !!store.get().error], ['CHECKING', null, true], JSON.stringify(change));
    server.detail = right;
    await store.load();
    assert.deepEqual([store.get().stage, trip(), store.get().error], ['ASSIGNED', 'T-1', '']);
  }
});

test('요약이 다른 호출의 것이거나 확정·운행 상태가 어긋나면 믿지 않는다', async () => {
  const base = setup().server.summary;
  for (const change of [{ call_id: 'C-9' }, { call_status: 'PROVISIONAL' }, { state_version: undefined }, { trip: null }, { trip: { ...base.trip!, status: 'CANCELED' } }]) {
    const { server, store, trip } = setup();
    server.summary = { ...server.summary, ...change } as Summary;
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], JSON.stringify(change));
  }
});

test('차량이 바뀐 것을 요약에서 알면, 상세를 읽기 전이나 못 읽어도 이전 차량을 지운다', async () => {
  const { store, move, breakOn, trip } = setup();
  await store.load();
  move(8, 'T-1', '서울 11가 1111');
  breakOn('/assignment', fail(503));
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
});

test('조회만 실패하면 보던 배정을 두고 오류를 알린다', async () => {
  for (const part of ['/dispatch', '/assignment']) {
    const { store, breakOn, trip } = setup();
    await store.load();
    breakOn(part, fail(503));
    await store.load();
    assert.deepEqual([store.get().stage, trip(), store.get().error], ['ASSIGNED', 'T-1', '실패']);
    assert.equal(watchOf(store.get()).every, 5000);
  }
});

/** 서버의 오류 응답을 공용 API가 바꿔 던진 그대로. */
const answered = (status: number, code: string): Promise<unknown> =>
  createApi({
    app: 'customer', baseUrl: '', store: { read: async () => null, write: async () => {} },
    fetch: (async () => Response.json({ error: code, message: '실패' }, { status })) as typeof fetch,
  }).request('GET', '/x').then(() => assert.fail('오류여야 한다'), (e: unknown) => e);

test('배차 요약이 403·404면 배정을 지우되 호출 화면으로 보내지 않고, 세 조회가 맞을 때 한 번만 돌아간다', async () => {
  for (const [status, code] of [[403, 'NOT_CALL_MEMBER'], [404, 'CALL_NOT_FOUND']] as const) {
    for (const isFirst of [false, true]) {
      const name = `${status} ${isFirst ? '첫 조회' : '배정을 보던 중'}`;
      const { server, store, search, breakOn, callOf, trip } = setup();
      if (!isFirst) {
        await store.load();
        assert.equal(trip(), 'T-1', name);
      }
      const stages: string[] = [];
      const seen: (string | null)[] = [];
      store.subscribe(() => {
        seen.push(trip());
        if (stages.at(-1) !== store.get().stage) stages.push(store.get().stage);
      });
      const refused = await answered(status, code);
      assert.ok(refused instanceof ApiError && refused.status === status && refused.code === code, name);
      breakOn('/dispatch', refused);
      server.paths = [];
      await store.load();
      assert.deepEqual([store.get().stage, trip(), store.get().error], ['DENIED', null, '실패'], name);
      assert.deepEqual(server.paths, [`/customer/calls/${CALL}/dispatch`], name);
      assert.equal(watchOf(store.get()).every, 30_000, name);
      search(8); // 나머지 두 조회가 맞아도 요약이 거부되는 동안에는 돌아가지 않는다
      await store.load();
      assert.equal(store.get().stage, 'DENIED', name);
      breakOn('/nothing', null);
      server.call = callOf(7, 'CONFIRMED'); // 요약은 풀렸지만 호출 상세가 아직 옛것이다
      await store.load();
      assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], name);
      search(8);
      await store.load();
      await store.load();
      assert.deepEqual([store.get().stage, store.get().error, stages], ['NONE', '', ['DENIED', 'CHECKING', 'NONE']], name);
      assert.ok(seen.every((id) => id === null), name);
    }
  }
});

test('요약이 거부된 뒤에도 소식을 받아 다시 확인하고, 이미 돌아갔거나 밀려난 조회의 거부로는 화면을 바꾸지 않는다', async () => {
  for (const status of [403, 404]) {
    const denied = setup();
    denied.breakOn('/dispatch', fail(status));
    await denied.store.load();
    denied.breakOn('/nothing', null);
    denied.store.onEvent({ type: 'auth.ok', data: {} });
    await denied.store.settled();
    assert.deepEqual([denied.store.get().stage, denied.trip()], ['ASSIGNED', 'T-1'], String(status));

    const returned = setup();
    const stages: string[] = [];
    returned.store.subscribe(() => {
      if (stages.at(-1) !== returned.store.get().stage) stages.push(returned.store.get().stage);
    });
    returned.search(8);
    await returned.store.load();
    returned.breakOn('/dispatch', fail(status));
    await returned.store.load();
    returned.breakOn('/nothing', null);
    await returned.store.load();
    assert.deepEqual(stages, ['CHECKING', 'NONE'], String(status));

    const late = setup();
    let release = () => {};
    const gate = new Promise<void>((resolve) => (release = resolve));
    let count = 0;
    late.server.onGet = async (path) => {
      if (!path.endsWith('/dispatch') || ++count > 1) return;
      await gate;
      throw fail(status);
    };
    const slow = late.store.load();
    await late.store.load();
    release();
    await slow;
    assert.deepEqual([late.store.get().stage, late.trip(), late.store.get().error], ['ASSIGNED', 'T-1', ''], String(status));
  }
});

test('상세만 거부되면 배정을 지우되, 배정이 없다고 보지 않아 호출 화면과 오가지 않는다', async () => {
  const { server, store, breakOn, trip } = setup();
  await store.load();
  breakOn('/assignment', fail(403, 'NOT_CALL_MEMBER'));
  server.reads = 0;
  await store.load();
  assert.deepEqual([store.get().stage, trip(), store.get().error, server.reads], ['DENIED', null, '실패', 2]);
  assert.equal(watchOf(store.get()).every, 30_000);
  breakOn('/none', null);
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['ASSIGNED', 'T-1']);
});

test('배정 상세가 아직 없는 서버에서는 요약의 운행과 차량으로 안내하고, 배정이 없다는 404는 보류한다', async () => {
  const { store, breakOn } = setup();
  breakOn('/assignment', fail(404, 'NOT_FOUND'));
  await store.load();
  const { stage, trip } = store.get();
  assert.deepEqual([stage, trip?.trip_id, trip?.vehicle.plate_number, trip?.driver_name, trip?.pickup, trip?.stops], ['ASSIGNED', 'T-1', '서울 32바 4829', '김도현', null, []]);
  breakOn('/assignment', fail(404, 'ASSIGNMENT_NOT_FOUND'));
  await store.load();
  assert.deepEqual([store.get().stage, store.get().trip], ['CHECKING', null]);
});

test('취소 알림을 받으면 조회가 끝나기 전에 차량을 지우고, 조회한 상태로 바꾼다', async () => {
  const { store, search, trip } = setup();
  await store.load();
  search(8);
  store.onEvent(canceled(8));
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
  await store.settled();
  assert.equal(store.get().stage, 'NONE');
});

test('다른 운행·다른 호출의 취소나 온전하지 않은 취소로는 지우지 않는다', async () => {
  for (const one of [canceled(8, 'T-0'), event('dispatch.canceled', 8, { trip_id: 'T-1' }, 'C-9'), { ...canceled(8), event_id: undefined }, { ...canceled(8), state_version: null }, { ...canceled(8), data: [] }]) {
    const { store, breakOn, trip } = setup();
    await store.load();
    breakOn('/dispatch', fail(503));
    store.onEvent(one as never);
    await store.settled();
    assert.equal(trip(), 'T-1', JSON.stringify(one));
  }
});

test('취소를 안 뒤에는 그보다 오래된 조회로 이전 차량을 되살리지 않는다', async () => {
  const { store, move, trip } = setup();
  await store.load();
  store.onEvent(canceled(9));
  await store.settled();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
  move(10, 'T-2', '서울 11가 1111', 'PR-9');
  await store.load();
  assert.equal(trip(), 'T-2');
});

test('다른 배정 알림이 오면 바로 숨기고, 알림과 같은 배정이나 더 새 버전이 조회될 때만 보여 준다', async () => {
  const cases: [string, [number, string, string, string] | null, string | null][] = [
    ['같은 버전에 옛 운행', [8, 'T-1', '서울 32바 4829', 'PR-5'], null], ['같은 버전·운행에 옛 제안', [8, 'T-2', '서울 11가 1111', 'PR-5'], null],
    ['알림과 일치', [8, 'T-2', '서울 11가 1111', 'PR-9'], 'T-2'], ['더 새 배정', [9, 'T-3', '서울 22가 2222', 'PR-10'], 'T-3'], ['조회 실패', null, null],
  ];
  for (const [name, to, shown] of cases) {
    const { store, move, breakOn, trip } = setup();
    await store.load();
    if (to) move(...to);
    else breakOn('/dispatch', fail(503));
    store.onEvent(assigned(8, 'T-2', 'PR-9'));
    assert.equal(trip(), null, `${name}: 바로 숨김`);
    await store.settled();
    assert.equal(trip(), shown, name);
  }
});

test('같은 알림이 두 번 오거나 지난 알림, 다른 호출의 알림이면 조회하지 않는다. 다시 연결되면 조회한다', async () => {
  const { server, store, move } = setup();
  await store.load();
  move(8);
  server.reads = 0;
  for (const one of [assigned(8, 'T-1'), assigned(8, 'T-1'), event('boarding.updated', 6, {}), assigned(9, 'T-9').type && event('dispatch.assigned', 9, { trip_id: 'T-9' }, 'C-9'), { type: 'message.received', data: {} }]) store.onEvent(one as never);
  await store.settled();
  assert.equal(server.reads, 2);
  store.onEvent({ type: 'auth.ok', data: {} });
  await store.settled();
  assert.equal(server.reads, 4);
});

test('늦게 온 옛 조회와 화면을 닫은 뒤의 결과는 버린다', async () => {
  const { server, store, move, trip } = setup();
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  let count = 0;
  server.onGet = async (path) => {
    if (path.endsWith('/assignment') && ++count === 1) await gate;
  };
  const slow = store.load();
  await new Promise((resolve) => setImmediate(resolve));
  move(8, 'T-2', '서울 11가 1111');
  await store.load();
  release();
  await slow;
  assert.equal(trip(), 'T-2');
  move(9, 'T-3', '서울 22가 2222');
  const last = store.load();
  store.close();
  await last;
  assert.equal(trip(), 'T-2');
});

test('배정 중에는 놓친 취소를 찾으려고 확인하고, 배정이 없으면 멈춘다', async () => {
  const { store, search } = setup();
  assert.equal(watchOf(store.get()).every, null);
  await store.load();
  assert.equal(watchOf(store.get()).every, 10_000);
  search(8);
  await store.refresh();
  assert.equal(store.get().stage, 'NONE');
  assert.equal(watchOf(store.get()).every, null);
});

test('이미 조회한 버전의 알림으로는 다시 조회하지 않고, 그보다 오래된 조회 결과는 믿지 않는다', async () => {
  const { server, store, move, trip } = setup();
  await store.load();
  server.reads = 0;
  store.onEvent(assigned(7, 'T-1'));
  store.onEvent(event('boarding.updated', 7, {}));
  await store.settled();
  assert.deepEqual([server.reads, trip()], [0, 'T-1']);
  move(6, 'T-0', '서울 00가 0000');
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
});

test('조회한 것과 같은 버전인데 다른 배정이라는 알림이 늦게 와도 바로 숨기고 다시 조회한다', async () => {
  const { server, store, trip } = setup();
  await store.load();
  server.reads = 0;
  store.onEvent(assigned(7, 'T-2', 'PR-9'));
  assert.equal(trip(), null);
  await store.settled();
  assert.ok(server.reads > 0);
  assert.equal(trip(), null);
});

test('새 배정 알림보다 오래된 조회로는 이전 차량을 되살리지 않는다', async () => {
  for (const [trip_id, proposal_id] of [['T-2', 'PR-9'], ['T-1', 'PR-9']]) {
    const { store, move, trip } = setup();
    await store.load();
    store.onEvent(assigned(8, trip_id, proposal_id));
    await store.settled();
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
    move(8, trip_id, '서울 11가 1111', proposal_id);
    await store.load();
    assert.deepEqual([trip(), store.get().trip?.proposal_id], [trip_id, proposal_id]);
  }
});

test('상세에서 더 새 배정을 봤으면, 뒤이은 오래된 조회로 이전 차량을 되살리지 않는다', async () => {
  const { server, store, move, breakOn, trip } = setup();
  await store.load();
  const old = server.detail;
  server.detail = { ...old, state_version: 8, trip_id: 'T-2', proposal_id: 'PR-9', vehicle: { ...old.vehicle, plate_number: '서울 11가 1111' } };
  let count = 0;
  server.onGet = async (path) => {
    if (path.endsWith('/assignment') && ++count === 1) server.detail = old;
  };
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
  move(8);
  breakOn('/assignment', fail(404, 'NOT_FOUND'));
  await store.load();
  assert.equal(trip(), null, '상세를 준 적이 있는 서버면 요약만으로 안내하지 않는다');
  breakOn('/none', null);
  move(8, 'T-2', '서울 11가 1111', 'PR-9');
  await store.load();
  assert.equal(trip(), 'T-2');
});

test('다른 호출의 상세에 있는 순번은 섞지 않는다', async () => {
  const { server, store, trip } = setup();
  const right = server.detail;
  server.detail = { ...right, call_id: 'C-9', state_version: 99 };
  await store.load();
  assert.equal(trip(), null);
  server.detail = right;
  await store.load();
  assert.equal(trip(), 'T-1');
});

test('상세가 없는 서버에서도 알림과 제안이 다른 요약은 믿지 않는다', async () => {
  const { store, move, breakOn, trip } = setup();
  breakOn('/assignment', fail(404, 'NOT_FOUND'));
  await store.load();
  assert.equal(trip(), 'T-1');
  store.onEvent(assigned(7, 'T-1', 'PR-6'));
  await store.settled();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
  move(8, 'T-1', '서울 32바 4829', 'PR-6');
  await store.load();
  assert.equal(store.get().trip?.proposal_id, 'PR-6');
});

test('요약의 제안이나 승차 시각이 바뀌었으면 상세를 못 읽어도 이전 배정을 지우고, 순번만 올랐으면 둔다', async () => {
  for (const [change, shown] of [['proposal', null], ['pickup_at', null], ['version', 'T-1']] as const) {
    const { server, store, move, breakOn, trip } = setup();
    await store.load();
    move(8, 'T-1', '서울 32바 4829', change === 'proposal' ? 'PR-6' : 'PR-5');
    if (change === 'pickup_at') server.summary.trip!.pickup_at = '2026-12-24T13:20:00Z';
    breakOn('/assignment', fail(503));
    await store.load();
    assert.equal(trip(), shown, change);
  }
});

test('상세를 기다리는 동안 같은 순번의 다른 배정 알림이 오면, 상세가 없는 서버에서도 요약의 옛 배정을 보이지 않는다', async () => {
  for (const [trip_id, proposal_id] of [['T-2', 'PR-6'], ['T-1', 'PR-6'], ['T-1', 'PR-5']]) {
    for (const hasDetail of [false, true]) {
      const { server, store, move, trip } = setup();
      let release = () => {};
      const gate = new Promise<void>((resolve) => (release = resolve));
      const seen: (string | null)[] = [];
      store.subscribe(() => seen.push(trip()));
      server.onGet = async (path) => {
        if (!path.endsWith('/assignment')) return;
        await gate;
        if (!hasDetail) throw fail(404, 'NOT_FOUND');
      };
      const first = store.load();
      await new Promise((resolve) => setImmediate(resolve));
      store.onEvent(assigned(7, trip_id, proposal_id));
      release();
      await first;
      await store.settled();
      const isOld = proposal_id === 'PR-6';
      assert.deepEqual([store.get().stage, trip()], isOld ? ['CHECKING', null] : ['ASSIGNED', 'T-1'], `${trip_id} ${proposal_id} ${hasDetail}`);
      if (isOld) assert.ok(seen.every((id) => id === null), '잠깐이라도 보이지 않는다');
      move(8, trip_id, '서울 11가 1111', proposal_id);
      await store.load();
      assert.deepEqual([trip(), store.get().trip?.proposal_id], [trip_id, proposal_id]);
    }
  }
});

test('보이던 배정이 풀리면 current와 호출 상세가 맞을 때 호출 화면으로 돌아간다', async () => {
  const { server, store, search, trip } = setup();
  await store.load();
  await store.load(); // 서버가 그대로면 선택했다고 해서 풀렸다고 보지 않는다
  assert.equal(store.get().stage, 'ASSIGNED');
  search(8);
  server.paths = [];
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['NONE', null]);
  assert.deepEqual([...server.paths].sort(), [`/customer/calls/${CALL}`, `/customer/calls/${CALL}/dispatch`, '/customer/calls/current']);
});

test('풀린 뒤 조회가 서로 어긋나면 이전 차량만 지우고 돌아가지 않는다', async () => {
  const { server, store, search, callOf, currentOf, trip } = setup();
  await store.load();
  for (const [call, current] of [
    [callOf(8, 'REQUESTED'), currentOf(7, 'REQUESTED')], [callOf(7, 'CONFIRMED'), currentOf(8, 'REQUESTED')],
    [callOf(8, 'REQUESTED'), null], [{ ...callOf(8, 'REQUESTED'), call_id: 'C-9' }, currentOf(8, 'REQUESTED')],
    [callOf(9, 'REQUESTED'), currentOf(9, 'REQUESTED')],
  ] as const) {
    search(8);
    server.call = call;
    server.current = current;
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], JSON.stringify([call, current]));
    assert.notEqual(store.get().error, '');
  }
  search(9);
  await store.load();
  assert.equal(store.get().stage, 'NONE');
});

test('확인 조회가 실패하면 재조회하고, 끝난 호출은 current가 없어도 돌아간다', async () => {
  for (const [part, error] of [['/current', fail(500)], [CALL, fail(403)], ['/current', fail(0, 'SESSION_CHANGED')]] as const) {
    const { store, search, breakOn, trip } = setup();
    await store.load();
    search(8);
    breakOn(part, error);
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], part);
    assert.equal(watchOf(store.get()).every, 5000);
    breakOn('/nothing', error);
    await store.load();
    assert.equal(store.get().stage, 'NONE');
  }
  const { server, store, search, callOf } = setup();
  await store.load();
  search(8);
  server.call = callOf(8, 'CANCELED');
  server.current = null;
  await store.load();
  assert.equal(store.get().stage, 'NONE');
});

test('풀린 것을 본 뒤의 늦은 옛 배정은 다시 보이지 않는다', async () => {
  const { server, store, search, trip } = setup();
  await store.load();
  const old = server.summary;
  search(8);
  server.current = null;
  await store.load();
  server.summary = old;
  await store.load();
  assert.deepEqual([store.get().stage, trip()], ['CHECKING', null]);
});

test('호출 상세나 current에서 본 더 늦은 버전보다 옛 배정은 다시 보이지 않는다', async () => {
  for (const newer of ['call', 'current'] as const) {
    const { server, store, move, search, callOf, currentOf, trip } = setup();
    await store.load();
    search(8);
    if (newer === 'call') server.call = callOf(10, 'REQUESTED');
    else server.current = currentOf(10, 'REQUESTED');
    await store.load();
    server.summary = { ...server.summary, call_status: 'CONFIRMED', dispatch_status: 'ASSIGNED', trip: (await setup()).server.summary.trip };
    move(9);
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], newer);
    move(10, 'T-2');
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['ASSIGNED', 'T-2'], newer);
  }
});

test('종료 상세와 current가 충돌하거나 이전 운행이 남아 있으면 돌아가지 않는다', async () => {
  const { server, store, search, callOf, currentOf } = setup();
  await store.load();
  const old = { trip_id: 'T-1', status: 'ASSIGNED' };
  for (const [call, current] of [
    [callOf(8, 'CANCELED'), currentOf(8, 'REQUESTED')],
    [callOf(8, 'CANCELED'), currentOf(7, 'CANCELED')],
    [callOf(8, 'CANCELED'), { ...currentOf(8, 'CANCELED'), trip: old }],
    [callOf(8, 'REQUESTED'), { ...currentOf(8, 'REQUESTED'), trip: old }],
    [{ ...callOf(8, 'REQUESTED'), trip_id: 'T-1' }, currentOf(8, 'REQUESTED')],
  ] as const) {
    search(8);
    server.call = call;
    server.current = current;
    await store.load();
    assert.equal(store.get().stage, 'CHECKING', JSON.stringify([call, current]));
  }
  server.call = { ...callOf(8, 'COMPLETED'), trip_id: 'T-1' }; // 끝난 호출은 운행 기록이 남는다
  server.current = null;
  await store.load();
  assert.equal(store.get().stage, 'NONE');
});

test('확인 조회 한쪽이 실패해도 다른 쪽에서 본 늦은 버전은 기억한다', async () => {
  for (const [newer, failing] of [['call', '/current'], ['current', CALL]] as const) {
    const { server, store, move, search, breakOn, callOf, currentOf, trip } = setup();
    const assignedSummary = server.summary;
    await store.load();
    search(8);
    if (newer === 'call') server.call = callOf(10, 'REQUESTED');
    else server.current = currentOf(10, 'REQUESTED');
    breakOn(failing, fail(500));
    await store.load();
    breakOn('/nothing', null);
    server.summary = assignedSummary;
    move(9, 'T-2');
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], newer);
  }
});

test('배정이 풀리면 탐색 중이든 새 제안이 왔든 호출 화면으로 한 번만 돌아간다', async () => {
  for (const isOffered of [false, true]) {
    const { server, store, search, callOf, currentOf, trip } = setup();
    await store.load();
    const stages: string[] = [];
    store.subscribe(() => {
      if (stages.at(-1) !== store.get().stage) stages.push(store.get().stage);
    });
    search(8);
    if (isOffered) {
      server.summary = { ...server.summary, call_status: 'PROVISIONAL', dispatch_status: 'WAITING_REPRESENTATIVES' };
      server.call = callOf(8, 'PROVISIONAL');
      server.current = { ...currentOf(8, 'PROVISIONAL'), active_proposal: { proposal_id: 'PR-9', status: 'REP_PENDING', expires_at: '2026-12-24T13:07:00Z', decision: null } };
    }
    store.onEvent(canceled(8));
    await store.settled();
    assert.deepEqual([stages, trip()], [['CHECKING', 'NONE'], null]);
    search(9);
    server.reads = 0;
    store.onEvent(event('proposal.created', 9, {}));
    store.onEvent({ type: 'auth.ok', data: {} });
    await store.settled();
    assert.equal(server.reads, 0, '돌아간 뒤의 소식은 호출 화면이 받는다');
    await store.load(); // 앱으로 돌아와 다시 조회해도 확인 중을 거치지 않는다
    assert.deepEqual(stages, ['CHECKING', 'NONE']);
  }
});

test('앱을 다시 켜면 기억 없이 서버의 상태로 복구한다', async () => {
  const searching = setup();
  searching.search(8);
  await searching.store.load();
  assert.deepEqual([searching.store.get().stage, searching.trip()], ['NONE', null]);
  const rematched = setup();
  rematched.move(9, 'T-2', '서울 11가 1111', 'PR-9');
  await rematched.store.load();
  assert.deepEqual([rematched.store.get().stage, rematched.trip(), rematched.store.get().trip?.vehicle.plate_number], ['ASSIGNED', 'T-2', '서울 11가 1111']);
});

test('확인 조회 한쪽이 늦어져도 먼저 온 늦은 버전은 바로 기억한다', async () => {
  for (const [newer, slow] of [['call', '/current'], ['current', CALL]] as const) {
    const { server, store, move, search, callOf, currentOf, trip } = setup();
    const assignedSummary = server.summary;
    await store.load();
    search(8);
    if (newer === 'call') server.call = callOf(10, 'REQUESTED');
    else server.current = currentOf(10, 'REQUESTED');
    server.onGet = (path) => (path.endsWith(slow) ? new Promise<void>(() => {}) : Promise.resolve());
    void store.load();
    await new Promise((done) => setTimeout(done, 10));
    server.onGet = async () => {};
    server.summary = assignedSummary;
    move(9, 'T-2');
    await store.load();
    assert.deepEqual([store.get().stage, trip()], ['CHECKING', null], newer);
  }
});
