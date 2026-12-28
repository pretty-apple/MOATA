import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError, createApi } from '../../../../packages/shared/src/api.ts';
import { blockReason, createDuty, watchOf, type Current, type Me } from './duty.ts';

const CAR = { vehicle_id: 'V1', plate_number: '서울 32바 4821', model: '쏘나타', color: '은색', taxi_type: 'MEDIUM' as const, capacity: 4 };
const SHIFT = { shift_id: 'S1', vehicle_id: 'V1', duty_status: 'ONLINE' as const, online_at: '2026-12-24T12:00:00Z' };
const ME: Me = { driver_id: 'D1', name: '김도현', account_status: 'ACTIVE', approval_status: 'APPROVED', is_pool_dispatch_enabled: true, vehicle: CAR, shift: null };
const PLACE = { lat: 37.5154, lng: 127.0731, accuracy_meters: 8 };
const measured = (isFresh = () => true) => ({ place: PLACE, isFresh });
const measure = async () => measured();
const lost = () => new ApiError(0, 'NETWORK', '인터넷 연결을 확인해 주세요.');
const event = (type: string, state_version: number, scope_id = 'S1') => ({ event_id: `${type}/${state_version}`, type, occurred_at: '2026-12-24T13:04:30Z', scope: 'SHIFT', scope_id, state_version, data: {} });

function setup({ isOnline = true } = {}) {
  const server = {
    me: { ...ME, shift: isOnline ? SHIFT : null } as Me,
    current: { server_time: '2026-12-24T13:04:30Z', duty_status: isOnline ? 'ONLINE' : 'OFFLINE', state_version: isOnline ? 5 : null, pending_request: null, trip: null } as Current,
    sent: [] as { path: string; body: unknown }[],
    reads: 0,
    onPost: (async () => ({})) as () => Promise<unknown>,
    onGet: (async () => {}) as (path: string) => Promise<void>,
    goOnline() {
      server.me.shift = SHIFT;
      server.current = { ...server.current, duty_status: 'ONLINE', state_version: 0 };
    },
  };
  const duty = createDuty((async (method: string, path: string, options?: { body?: unknown }) => {
    if (method === 'POST') {
      server.sent.push({ path, body: options?.body });
      return server.onPost();
    }
    if (path === '/driver/dispatch/current') server.reads++;
    const answer = structuredClone(path === '/driver/auth/me' ? server.me : server.current);
    await server.onGet(path);
    return answer;
  }) as never);
  duty.open();
  return { server, duty };
}

test('자격과 차량이 있어야 시작할 수 있고, 아니면 이유를 알린다', () => {
  assert.equal(blockReason(ME), '');
  assert.match(blockReason({ ...ME, approval_status: 'PENDING' }), /심사/);
  assert.match(blockReason({ ...ME, account_status: 'SUSPENDED' }), /정지/);
  assert.match(blockReason({ ...ME, vehicle: null }), /차량/);
});

test('기사 정보를 모르거나 자격이 없으면 근무를 만들지 않는다', async () => {
  const { server, duty } = setup({ isOnline: false });
  await assert.rejects(duty.start(measure), ApiError);
  server.me.approval_status = 'PENDING';
  await duty.load();
  await assert.rejects(duty.start(measure), /심사/);
  assert.equal(server.sent.length, 0);
});

test('연달아 눌러도 근무 요청은 한 번이고, 영업 중이면 보내지 않는다', async () => {
  const { server, duty } = setup({ isOnline: false });
  await duty.load();
  server.onPost = async () => server.goOnline();
  await Promise.all([duty.start(measure), duty.start(measure)]);
  await duty.start(measure);
  assert.deepEqual(server.sent, [{ path: '/driver/shifts', body: PLACE }]);
  assert.equal(duty.get().me?.shift?.shift_id, 'S1');
  assert.equal(duty.get().current?.duty_status, 'ONLINE');
});

test('위치를 재지 못하면 근무를 만들지 않고 이유를 알리며, 다시 누르면 새로 잰다', async () => {
  const { server, duty } = setup({ isOnline: false });
  await duty.load();
  await assert.rejects(duty.start(async () => { throw new ApiError(0, 'NO_LOCATION', '위치를 찾지 못했어요.'); }), /위치를 찾지/);
  assert.equal(server.sent.length, 0);
  server.onPost = async () => server.goOnline();
  await duty.start(measure);
  assert.deepEqual(server.sent, [{ path: '/driver/shifts', body: PLACE }]);
});

test('자격이 없거나 이미 영업 중이면 위치를 재지 않는다', async () => {
  let count = 0;
  const counted = async () => (count++, measured());
  const { server, duty } = setup({ isOnline: false });
  server.me.vehicle = null;
  await duty.load();
  await assert.rejects(duty.start(counted), /차량/);
  const { duty: on } = setup();
  await on.load();
  await on.start(counted);
  assert.equal(count, 0);
});

test('위치를 재는 동안 로그아웃하거나 자격을 잃거나 근무가 생기면 보내지 않는다', async () => {
  type Change = (server: ReturnType<typeof setup>['server'], duty: ReturnType<typeof setup>['duty']) => unknown;
  const changes: [Change, RegExp | null][] = [
    [(_, duty) => duty.close(), null],
    [(server, duty) => ((server.me.account_status = 'SUSPENDED'), duty.load()), /정지/],
    [(server, duty) => (server.goOnline(), duty.load()), null],
  ];
  for (const [change, reason] of changes) {
    const { server, duty } = setup({ isOnline: false });
    await duty.load();
    const starting = duty.start(async () => (await change(server, duty), measured()));
    if (reason) await assert.rejects(starting, reason);
    else await starting;
    assert.equal(server.sent.length, 0);
  }
});

test('로그인을 갱신하는 동안 위치가 오래되거나 자격을 잃거나 근무가 생기면 다시 보내지 않고, 그대로면 한 번 더 보낸다', async () => {
  type Server = ReturnType<typeof setup>['server'];
  const cases: { change: (server: Server) => void; passed: number; posts: number; reason: RegExp | null }[] = [
    { change: () => {}, passed: 9000, posts: 2, reason: null },
    { change: () => {}, passed: 10_800, posts: 1, reason: /위치를 다시 확인해야/ },
    { change: (server) => (server.me.account_status = 'SUSPENDED'), passed: 0, posts: 1, reason: /정지/ },
    { change: (server) => server.goOnline(), passed: 0, posts: 1, reason: null },
  ];
  for (const { change, passed, posts, reason } of cases) {
    const { server } = setup({ isOnline: false });
    let sent = 0;
    let waited = 0;
    let isRefreshed = false;
    const api = createApi({
      app: 'driver', baseUrl: '', store: { read: async () => ({ access_token: 'old', refresh_token: 'r' }), write: async () => {} },
      fetch: async (url, init) => {
        const path = String(url).replace('/api/v1', '');
        const answer = (status: number, data: unknown) => new Response(JSON.stringify({ data, error: status === 200 ? null : 'UNAUTHORIZED' }), { status });
        if (path.endsWith('/auth/tokens')) {
          change(server);
          await duty.load();
          waited = passed;
          isRefreshed = true;
          return answer(200, { access_token: 'new', refresh_token: 'r' });
        }
        if (init!.method === 'GET') return answer(200, path === '/driver/auth/me' ? server.me : server.current);
        sent++;
        assert.deepEqual(JSON.parse(String(init!.body)), PLACE);
        if (!isRefreshed) return answer(401, null);
        server.goOnline();
        return answer(200, {});
      },
    });
    await api.load();
    const duty = createDuty(api.inSession(api.getSession()));
    duty.open();
    await duty.load();
    const starting = duty.start(async () => measured(() => waited <= 10_000));
    if (reason) await assert.rejects(starting, reason);
    else await starting;
    assert.equal(sent, posts);
    assert.equal(!!duty.get().me?.shift, !reason);
  }
});

test('시작 응답을 잃으면 다시 보내지 않고 내 근무부터 확인한다', async () => {
  const { server, duty } = setup({ isOnline: false });
  await duty.load();
  server.onPost = async () => {
    server.goOnline();
    throw lost();
  };
  await duty.start(measure);
  assert.equal(duty.get().me?.shift?.shift_id, 'S1');
  assert.equal(server.sent.length, 1);
});

test('시작 응답을 잃었고 근무도 없으면 실패를 알리고, 다시 누르면 한 번 더 보낸다', async () => {
  const { server, duty } = setup({ isOnline: false });
  await duty.load();
  server.onPost = async () => {
    throw lost();
  };
  await assert.rejects(duty.start(measure), /인터넷/);
  server.onPost = async () => server.goOnline();
  await duty.start(measure);
  assert.equal(server.sent.length, 2);
  assert.equal(duty.get().me?.shift?.shift_id, 'S1');
});

test('서버가 거절하면 이유를 그대로 알리고 바뀐 자격을 다시 읽는다', async () => {
  const { server, duty } = setup({ isOnline: false });
  await duty.load();
  server.onPost = async () => {
    server.me.account_status = 'SUSPENDED';
    throw new ApiError(403, 'DRIVER_SUSPENDED', '이용이 정지된 계정입니다.');
  };
  await assert.rejects(duty.start(measure), /정지된 계정/);
  assert.equal(duty.get().me?.account_status, 'SUSPENDED');
  assert.equal(duty.get().me?.shift, null);
});

test('로그아웃한 뒤에 온 시작 결과는 버린다', async () => {
  const { server, duty } = setup({ isOnline: false });
  await duty.load();
  server.onPost = async () => {
    server.goOnline();
    duty.close();
  };
  await duty.start(measure);
  assert.equal(duty.get().me?.shift, null);
});

test('앱을 다시 열면 배정·운행 중인 근무도 그대로 복원한다', async () => {
  for (const status of ['ASSIGNED', 'ON_TRIP'] as const) {
    const { server, duty } = setup();
    server.me.shift = { ...SHIFT, duty_status: status };
    server.current.duty_status = status;
    await duty.load();
    assert.equal(duty.get().current?.duty_status, status);
    await duty.start(measure);
    assert.equal(server.sent.length, 0);
  }
});

test('같은 이벤트와 지난 이벤트, 관계없는 이벤트로는 다시 조회하지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.current.state_version = 7;
  server.reads = 0;
  for (const version of [7, 7, 6]) duty.onEvent(event('dispatch.requested', version));
  duty.onEvent({ type: 'contact.updated', data: {} });
  await duty.settled();
  assert.equal(server.reads, 1);
});

test('다시 연결되거나 대상·버전이 온전하지 않은 알림이 오면 조회한다', async () => {
  const { server, duty } = setup();
  await duty.load();
  for (const one of [{ type: 'auth.ok', data: {} }, { type: 'dispatch.canceled', data: {} }]) {
    server.reads = 0;
    duty.onEvent(one);
    await duty.settled();
    assert.equal(server.reads, 1);
  }
});

test('취소 알림만으로 대기 중이라고 하지 않고, 조회한 근무 상태를 따른다', async () => {
  for (const status of ['ONLINE', 'OFFLINE'] as const) {
    const { server, duty } = setup();
    server.me.shift = { ...SHIFT, duty_status: 'ASSIGNED' };
    server.current.duty_status = 'ASSIGNED';
    await duty.load();
    server.me.shift = status === 'ONLINE' ? SHIFT : null;
    server.current = { ...server.current, duty_status: status, state_version: status === 'ONLINE' ? 6 : null };
    duty.onEvent(event('dispatch.canceled', 6));
    assert.equal(duty.get().current?.duty_status, 'ASSIGNED');
    await duty.settled();
    assert.equal(duty.get().current?.duty_status, status);
    assert.equal(!!duty.get().me?.shift, status === 'ONLINE');
  }
});

test('알림보다 오래된 조회 결과는 반영하지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  duty.onEvent(event('dispatch.assigned', 9));
  await duty.settled();
  assert.equal(duty.get().current?.state_version, 5);
  assert.ok(duty.get().error);
  server.current = { ...server.current, duty_status: 'ASSIGNED', state_version: 9 };
  await duty.load();
  assert.equal(duty.get().error, '');
  assert.equal(duty.get().current?.duty_status, 'ASSIGNED');
});

test('늦게 온 옛 조회는 새 조회를 덮지 않는다', async () => {
  const { server, duty } = setup();
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  let count = 0;
  server.onGet = async (path) => {
    if (path === '/driver/dispatch/current' && ++count === 1) await gate;
  };
  const slow = duty.load();
  await new Promise((resolve) => setImmediate(resolve));
  server.current = { ...server.current, duty_status: 'ASSIGNED', state_version: 6 };
  await duty.load();
  release();
  await slow;
  assert.equal(duty.get().current?.duty_status, 'ASSIGNED');
});

test('근무가 바뀌면 새 상태를 읽기 전에도 이전 근무의 상태를 버린다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.me.shift = { ...SHIFT, shift_id: 'S2' };
  server.current = { ...server.current, state_version: 1 };
  server.onGet = async (path) => {
    if (path === '/driver/dispatch/current') throw lost();
  };
  await duty.load();
  assert.equal(duty.get().me?.shift?.shift_id, 'S2');
  assert.equal(duty.get().current, null);
  server.onGet = async () => {};
  duty.onEvent(event('dispatch.requested', 1, 'S2'));
  await duty.settled();
  assert.equal(duty.get().current?.state_version, 1);
});

test('근무가 끝난 것을 알면, 다시 확인하지 못해도 이전 근무를 바로 버린다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.current = { ...server.current, duty_status: 'OFFLINE', state_version: null };
  let count = 0;
  server.onGet = async (path) => {
    if (path === '/driver/auth/me' && ++count === 2) throw new ApiError(503, 'X', '실패');
  };
  await duty.load(); // 내 정보는 종료 전에 읽은 옛 응답이다
  assert.equal(duty.get().me?.shift, null);
  assert.equal(duty.get().current?.duty_status, 'OFFLINE');
  assert.equal(duty.get().error, '실패');
});

test('sys.ping의 버전이 더 크면 다시 조회하고, 같거나 없으면 조회하지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.reads = 0;
  duty.onEvent({ type: 'sys.ping', data: {} });
  duty.onEvent({ type: 'sys.ping', state_version: 5, data: {} });
  assert.equal(server.reads, 0);
  server.current.state_version = 6;
  duty.onEvent({ type: 'sys.ping', state_version: 6, data: {} });
  await duty.settled();
  assert.equal(server.reads, 1);
});

test('권한이 없어지면 근무를 지워 위치 전송을 멈추고, 통신 실패면 남긴다', async () => {
  for (const [status, isLeft] of [[403, false], [404, false], [503, true]] as const) {
    const { server, duty } = setup();
    await duty.load();
    server.onGet = async () => {
      throw new ApiError(status, 'X', '실패');
    };
    await duty.load();
    assert.equal(!!duty.get().me?.shift, isLeft);
    assert.equal(duty.get().error, '실패');
  }
});

test('영업 중에는 놓친 알림을 5초마다 확인하고, 영업 전에는 확인하지 않는다', async () => {
  const { duty } = setup();
  assert.equal(watchOf(duty.get()).every, null);
  await duty.load();
  assert.equal(watchOf(duty.get()).every, 5000);
  const { duty: off } = setup({ isOnline: false });
  await off.load();
  assert.equal(watchOf(off.get()).every, null);
  assert.equal(watchOf({ ...off.get(), error: '실패' }).every, 5000);
});
