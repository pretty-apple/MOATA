import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError, createApi } from '../../../../packages/shared/src/api.ts';
import { createDuty, type Me } from '../shift/duty.ts';
import { canReply, countOf, createOffer, currentOf, isRiding, partyOf, requestOf, watchOf, type Current, type PastTrip, type Request } from './offer.ts';

const NOW = Date.parse('2026-12-24T13:04:30Z');
const CAR = { vehicle_id: 'V1', plate_number: '서울 32바 4821', model: '쏘나타', color: '은색', taxi_type: 'MEDIUM' as const, capacity: 4 };
const SHIFT = { shift_id: 'S1', vehicle_id: 'V1', duty_status: 'ONLINE' as const, online_at: '2026-12-24T12:00:00Z' };
const ME: Me = { driver_id: 'D1', name: '김도현', account_status: 'ACTIVE', approval_status: 'APPROVED', is_pool_dispatch_enabled: true, vehicle: CAR, shift: null };
const asked = (over: Partial<Request> = {}): Request => ({
  proposal_id: 'PR-5', version: 1, attempt_no: 1, respond_by: '2026-12-24T13:04:41Z', pickup: { pickup_zone_id: 'B', name: 'B구역', bay_id: 'B-3', bay_name: '3번 칸', lat: 37.5, lng: 127 },
  pickup_at: '2026-12-24T13:15:00Z', entrance_name: '동문', passenger_count: 3, dropoff_areas: ['송파구 잠실동'], estimated_income_krw: 25000, remaining_seconds: 11, can_respond: true, is_pickup_blocked: false, ...over,
});
const TRIP = { trip_id: 'T-1', proposal_id: 'PR-5', trip_status: 'ASSIGNED', is_pickup_blocked: false } as NonNullable<Current['trip']>;
const lost = () => new ApiError(0, 'NETWORK', '인터넷 연결을 확인해 주세요.');
const event = (type: string, state_version: number, data: object, scope_id = 'S1') => ({ event_id: `${type}/${state_version}`, type, occurred_at: '2026-12-24T13:04:30Z', scope: 'SHIFT', scope_id, state_version, data });
const closing = { proposal_id: 'PR-5', version: 1, attempt_no: 1, reason: 'TIMEOUT' };

/** 근무와 배차 응답을 실제처럼 이어, 화면이 보는 상태로 합쳐 본다. */
function join(request: never, now: () => number | null, newKey: () => string) {
  const duty = createDuty(request);
  const offer = createOffer({ duty, request, now, newKey, wait: async () => {} });
  return {
    ...duty, reply: offer.reply,
    get: () => ({ ...duty.get(), current: currentOf(duty), ...offer.get() }),
    subscribe: (notify: () => void) => [duty.subscribe(notify), offer.subscribe(notify)],
    onEvent: (event: Parameters<typeof offer.onEvent>[0]) => {
      offer.onEvent(event);
      duty.onEvent(event);
    },
  };
}

function setup({ request = asked() as Request | null, isOnline = true } = {}) {
  const server = {
    me: { ...ME, shift: isOnline ? SHIFT : null } as Me,
    current: { server_time: '2026-12-24T13:04:30Z', duty_status: isOnline ? 'ONLINE' : 'OFFLINE', state_version: isOnline ? 5 : null, pending_request: request, trip: null } as Current,
    past: null as PastTrip | null,
    now: NOW as number | null,
    sent: [] as { path: string; body: unknown; key?: string }[],
    onPost: (async () => ({})) as (path: string) => Promise<unknown>,
    onGet: (async () => {}) as (path: string) => Promise<void>,
  };
  let keys = 0;
  const duty = join(
    (async (method: string, path: string, options: { body?: unknown; idempotencyKey?: string } = {}) => {
      if (method === 'POST') {
        server.sent.push({ path, body: options.body, key: options.idempotencyKey });
        return server.onPost(path);
      }
      if (path.startsWith('/driver/trips/') && !server.past) throw new ApiError(404, 'NOT_FOUND', '');
      const answer = structuredClone(path === '/driver/auth/me' ? server.me : path.startsWith('/driver/trips/') ? server.past : server.current);
      await server.onGet(path);
      return answer;
    }) as never,
    () => server.now, () => `key-${++keys}`,
  );
  duty.open();
  const accept = () => {
    server.current = { ...server.current, duty_status: 'ASSIGNED', state_version: 7, pending_request: null, trip: TRIP };
    return { proposal_status: 'CONFIRMED', trip_id: 'T-1' };
  };
  return { server, duty, accept };
}

test('마감 정각부터, 시각을 모를 때, 배정된 뒤에는 응답할 수 없다', async () => {
  const { duty } = setup();
  await duty.load();
  const state = duty.get();
  assert.equal(canReply(state, NOW), true);
  assert.equal(canReply(state, Date.parse('2026-12-24T13:04:41Z')), false);
  assert.equal(canReply(state, null), false);
  assert.equal(canReply({ ...state, current: { ...state.current!, trip: TRIP } }, NOW), false);
  assert.equal(canReply({ ...state, current: { ...state.current!, duty_status: 'ASSIGNED' } }, NOW), false);
});

test('수락: 정해진 본문을 한 번만 보내고, 조회한 배정을 보여 준다', async () => {
  const { server, duty, accept } = setup();
  await duty.load();
  server.onPost = async () => accept();
  await Promise.all([duty.reply('ACCEPTED'), duty.reply('ACCEPTED'), duty.reply('REJECTED', 'UNAVAILABLE')]);
  assert.deepEqual(server.sent, [{
    path: '/driver/dispatch-proposals/PR-5/responses', body: { version: 1, attempt_no: 1, decision: 'ACCEPTED' }, key: 'key-1',
  }]);
  assert.equal(duty.get().current?.pending_request ?? null, null);
  assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
  assert.equal(duty.get().reply, null);
});

test('거절: 사유를 함께 보내고 카드를 닫는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    server.current = { ...server.current, state_version: 6, pending_request: null };
    return { attempt_status: 'DECLINED', attempt_no: 1, proposal_status: 'DRIVER_PENDING', retry_pending: true };
  };
  await duty.reply('REJECTED', 'UNAVAILABLE');
  assert.deepEqual(server.sent[0].body, { version: 1, attempt_no: 1, decision: 'DECLINED', decline_reason: 'UNAVAILABLE' });
  assert.equal(duty.get().current?.pending_request ?? null, null);
});

test('거절 응답을 잃어도 같은 키와 같은 DECLINED 본문으로 다시 보낸다', async () => {
  const { server, duty } = setup();
  await duty.load();
  let count = 0;
  server.onPost = async () => {
    if (++count === 1) throw lost();
    server.current = { ...server.current, state_version: 6, pending_request: null };
    return { proposal_id: 'PR-5', decision: 'DECLINED', result: 'DECLINED', trip_id: null, duty_status: 'ONLINE', state_version: 6 };
  };
  await duty.reply('REJECTED', 'UNAVAILABLE');
  assert.equal(server.sent.length, 2);
  assert.deepEqual(server.sent[0], server.sent[1]);
  assert.deepEqual(server.sent[0].body, { version: 1, attempt_no: 1, decision: 'DECLINED', decline_reason: 'UNAVAILABLE' });
  assert.equal(duty.get().current?.pending_request ?? null, null);
});

test('본문이 같아도 제안이 다르면 다른 키를 쓴다', async () => {
  const { server, duty } = setup();
  await duty.load();
  for (const [proposal_id, state_version] of [['PR-5', 6], ['PR-6', 7]] as const) {
    server.current = { ...server.current, state_version, pending_request: asked({ proposal_id }) };
    await duty.load();
    server.onPost = async () => ((server.current = { ...server.current, pending_request: null }), {});
    await duty.reply('REJECTED', 'UNAVAILABLE');
  }
  assert.deepEqual(server.sent.map(({ path }) => path), ['PR-5', 'PR-6'].map((id) => `/driver/dispatch-proposals/${id}/responses`));
  assert.deepEqual(server.sent[0].body, server.sent[1].body);
  assert.notEqual(server.sent[0].key, server.sent[1].key);
});

test('409와 410이면 카드를 닫고 이유를 알리며 다시 보내지 않는다', async () => {
  for (const [status, code] of [[409, 'PROPOSAL_VERSION_CONFLICT'], [409, 'PROPOSAL_ALREADY_CLOSED'], [409, 'RECHECK_FAILED'], [410, 'PROPOSAL_EXPIRED']] as const) {
    for (const decision of ['ACCEPTED', 'REJECTED'] as const) {
      const { server, duty } = setup();
      await duty.load();
      server.onPost = async () => {
        throw new ApiError(status, code, '끝난 요청이에요.');
      };
      await duty.reply(decision, decision === 'REJECTED' ? 'UNAVAILABLE' : undefined);
      assert.equal(server.sent.length, 1);
      assert.equal(duty.get().current?.pending_request ?? null, null);
      assert.equal(duty.get().notice, '끝난 요청이에요.');
    }
  }
});

test('앞선 요청이 없을 때 제안 ID가 빠진 요청이 와도 조회가 실패하지 않는다', async () => {
  const { server, duty } = setup({ request: null });
  await duty.load();
  server.current = { ...server.current, state_version: 6, pending_request: { ...asked(), proposal_id: undefined } as never };
  await duty.load();
  assert.equal(duty.get().error, '');
  assert.equal(requestOf(duty.get().current), null);
});

test('503이나 응답 유실 뒤 아직 열려 있으면 같은 키와 본문으로 다시 보낸다', async () => {
  const { server, duty, accept } = setup();
  await duty.load();
  const seen: boolean[] = [];
  duty.subscribe(() => seen.push(!!duty.get().reply?.isUnsure));
  let count = 0;
  server.onPost = async () => {
    if (++count === 1) throw new ApiError(503, 'DISPATCH_UNAVAILABLE', '잠시 뒤');
    return accept();
  };
  await duty.reply('ACCEPTED');
  assert.equal(server.sent.length, 2);
  assert.deepEqual(server.sent[0], server.sent[1]);
  assert.ok(seen.includes(true));
  assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
});

test('응답을 잃었지만 저장됐으면 다시 보내지 않고 배정을 보여 준다', async () => {
  const { server, duty, accept } = setup();
  await duty.load();
  server.onPost = async () => {
    accept();
    throw lost();
  };
  await duty.reply('ACCEPTED');
  assert.equal(server.sent.length, 1);
  assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
});

test('지난 요청이라는 답이 오면 카드를 닫고 이유를 보여 준다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    server.current = { ...server.current, state_version: 6, pending_request: null };
    throw new ApiError(409, 'ATTEMPT_EXPIRED', '응답 시간이 지났습니다.');
  };
  await duty.reply('ACCEPTED');
  assert.equal(duty.get().current?.pending_request ?? null, null);
  assert.equal(duty.get().notice, '응답 시간이 지났습니다.');
});

test('400이면 요청을 지우지 않고 스스로 다시 보내지도 않는다. 다시 누르면 같은 키를 쓴다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    throw new ApiError(400, 'INVALID_REQUEST', '유효하지 않은 요청입니다.');
  };
  await duty.reply('ACCEPTED');
  assert.equal(server.sent.length, 1);
  assert.equal(duty.get().current?.pending_request?.proposal_id, 'PR-5');
  await duty.reply('ACCEPTED');
  assert.deepEqual(server.sent.map((s) => s.key), ['key-1', 'key-1']);
});

test('닫힘 알림은 제안·버전·시도가 모두 같을 때만 카드를 닫는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  duty.onEvent(event('dispatch.request_closed', 6, { ...closing, attempt_no: 2 }));
  assert.equal(duty.get().current?.pending_request?.attempt_no, 1);
  server.current = { ...server.current, state_version: 7, pending_request: null };
  duty.onEvent(event('dispatch.request_closed', 7, closing));
  assert.equal(duty.get().current?.pending_request ?? null, null);
  assert.match(duty.get().notice, /시간/);
});

test('근무가 바뀌면 이전 요청을 버리고 새 근무의 이벤트를 따른다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.me.shift = { ...SHIFT, shift_id: 'S2' };
  server.current = { ...server.current, state_version: 1, pending_request: null };
  duty.onEvent(event('dispatch.canceled', 1, {}, 'S2'));
  await duty.settled();
  assert.equal(duty.get().me?.shift?.shift_id, 'S2');
  assert.equal(duty.get().current?.pending_request ?? null, null);
});

test('조회가 실패하면 보던 상태를 두고 오류를 알린다. 다음 조회가 되면 오류를 지운다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onGet = async () => {
    throw lost();
  };
  await duty.load();
  assert.ok(duty.get().error);
  assert.equal(duty.get().current?.duty_status, 'ONLINE');
  server.onGet = async () => {};
  await duty.load();
  assert.equal(duty.get().error, '');
});

test('로그아웃한 뒤에 온 결과는 버리고 다시 보내지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  const before = duty.get().current;
  server.onPost = async () => {
    duty.close();
    throw lost();
  };
  await duty.reply('ACCEPTED');
  assert.equal(server.sent.length, 1);
  server.current = { ...server.current, pending_request: null };
  await duty.load();
  assert.equal(duty.get().current, before);
});

test('수락 결과를 잃은 사이에 요청이 끝났으면 확정으로 보이지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    server.current = { ...server.current, state_version: 6, pending_request: null };
    throw lost();
  };
  await duty.reply('ACCEPTED');
  assert.equal(duty.get().current?.trip ?? null, null);
  assert.match(duty.get().notice, /확정되지 않았어요/);
});

const tick = () => new Promise((resolve) => setImmediate(resolve));

test('승차 지점이 막히면 수락할 수 없고, 다시 조회해 풀리면 수락할 수 있다', async () => {
  const { server, duty, accept } = setup({ request: asked({ can_respond: false, is_pickup_blocked: true }) });
  await duty.load();
  assert.equal(canReply(duty.get(), NOW), false);
  await duty.reply('ACCEPTED');
  assert.equal(server.sent.length, 0);
  server.current.pending_request = asked();
  await duty.refresh();
  assert.equal(canReply(duty.get(), NOW), true);
  server.onPost = async () => accept();
  await duty.reply('ACCEPTED');
  assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
});

test('결과를 모르는 사이에 막히면 다시 보내지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    server.current.pending_request = asked({ can_respond: false, is_pickup_blocked: true });
    throw lost();
  };
  await duty.reply('ACCEPTED');
  assert.equal(server.sent.length, 1);
});

test('마감 전에 연 조회가 정각에 끝나면 다시 보내지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    server.onGet = async () => void (server.now = Date.parse('2026-12-24T13:04:41Z'));
    throw new ApiError(503, 'DISPATCH_UNAVAILABLE', '잠시 뒤');
  };
  await duty.reply('ACCEPTED');
  assert.equal(server.sent.length, 1);
});

test('새 배정을 확인한 뒤 늦게 온 옛 조회로 다시 보내지 않는다', async () => {
  const { server, duty, accept } = setup();
  await duty.load();
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  server.onPost = async () => {
    let count = 0;
    server.onGet = async (path) => {
      if (path === '/driver/dispatch/current' && ++count === 1) await gate;
    };
    throw lost();
  };
  const reply = duty.reply('ACCEPTED');
  while (!duty.get().reply?.isUnsure) await tick();
  await tick();
  accept();
  await duty.load();
  release();
  await reply;
  assert.equal(server.sent.length, 1);
  assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
});

test('수락 결과의 운행과 지금 운행이 다르면 알린다', async () => {
  const { server, duty, accept } = setup();
  await duty.load();
  server.onPost = async () => {
    const answer = accept();
    server.current.trip = { ...TRIP, trip_id: 'T-2' };
    return answer;
  };
  await duty.reply('ACCEPTED');
  assert.match(duty.get().notice, /바뀌었어요/);
});

test('수락하는 동안 배정 알림이 와도 확정되지 않았다고 하지 않는다', async () => {
  const { server, duty, accept } = setup();
  await duty.load();
  server.onPost = async () => {
    const answer = accept();
    let count = 0;
    server.onGet = async (path) => {
      if (path === '/driver/auth/me' && ++count === 1) duty.onEvent(event('dispatch.assigned', 7, { trip_id: 'T-1' }));
    };
    return answer;
  };
  await duty.reply('ACCEPTED');
  assert.equal(duty.get().notice, '');
  assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
});

test('다른 근무의 알림이나 대상·버전이 없는 알림으로는 카드를 지우지 않고 조회만 한다', async () => {
  for (const change of [{ scope_id: 'S9' }, { scope: 'CALL' }, { scope: undefined, scope_id: undefined, state_version: undefined }, { state_version: null }]) {
    const { server, duty } = setup();
    await duty.load();
    duty.onEvent({ ...event('dispatch.request_closed', 6, closing), ...change });
    assert.equal(duty.get().current?.pending_request?.proposal_id, 'PR-5');
    server.current = { ...server.current, duty_status: 'ASSIGNED', pending_request: null, trip: TRIP };
    await duty.load();
    duty.onEvent({ ...event('dispatch.canceled', 7, { trip_id: 'T-1' }), ...change });
    assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
    await duty.settled();
    assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
  }
});

test('한 일행만 취소하면 운행을 두고, 내 운행의 전체 취소만 바로 닫는다', async () => {
  const { server, duty } = setup({ request: null });
  server.current = { ...server.current, duty_status: 'ASSIGNED', trip: TRIP };
  await duty.load();
  server.current.state_version = 6;
  duty.onEvent(event('group.party_canceled', 6, { trip_id: 'T-1' }));
  await duty.settled();
  assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
  server.current.state_version = 7;
  duty.onEvent(event('dispatch.canceled', 7, { trip_id: 'T-0' }));
  assert.equal(duty.get().current?.trip?.trip_id, 'T-1');
  duty.onEvent(event('dispatch.canceled', 8, { trip_id: 'T-1' }));
  assert.equal(duty.get().current?.trip ?? null, null);
});

test('알림보다 오래된 조회 결과는 반영하지 않는다', async () => {
  const { server, duty } = setup({ request: null });
  server.current = { ...server.current, duty_status: 'ASSIGNED', trip: TRIP };
  await duty.load();
  duty.onEvent(event('dispatch.canceled', 9, { trip_id: 'T-1' }));
  await duty.settled();
  assert.equal(duty.get().current?.trip ?? null, null);
  assert.ok(duty.get().error);
  server.current = { ...server.current, duty_status: 'ONLINE', state_version: 9, trip: null };
  await duty.load();
  assert.equal(duty.get().error, '');
});

test('권한이 없어지면 보던 배정을 지우고, 통신 실패면 남긴다', async () => {
  for (const [status, isLeft] of [[403, false], [503, true]] as const) {
    const { server, duty } = setup({ request: null });
    server.current = { ...server.current, duty_status: 'ASSIGNED', trip: TRIP };
    await duty.load();
    server.onGet = async () => {
      throw new ApiError(status, 'X', '실패');
    };
    await duty.load();
    assert.equal(!!duty.get().current?.trip, isLeft);
    assert.ok(duty.get().error);
  }
});

test('401 뒤 토큰을 갱신하는 사이에 마감되면 다시 보내지 않고, 마감 전이면 같은 키로 한 번 더 보낸다', async () => {
  for (const [at, count] of [['2026-12-24T13:04:41Z', 1], ['2026-12-24T13:04:34Z', 2]] as const) {
    let now = NOW;
    const { server } = setup();
    const posts: (string | null)[] = [];
    let isRefreshed = false;
    const api = createApi({
      app: 'driver', baseUrl: '', store: { read: async () => ({ access_token: 'old', refresh_token: 'r' }), write: async () => {} },
      fetch: async (url, init) => {
        const path = String(url).replace('/api/v1', '');
        const answer = (status: number, data: unknown) => new Response(JSON.stringify({ data, error: status === 200 ? null : 'UNAUTHORIZED' }), { status });
        if (path.endsWith('/auth/tokens')) {
          isRefreshed = true;
          now = Date.parse(at);
          return answer(200, { access_token: 'new', refresh_token: 'r' });
        }
        if (init!.method === 'GET') return answer(200, path === '/driver/auth/me' ? server.me : server.current);
        posts.push(new Headers(init!.headers).get('Idempotency-Key'));
        return isRefreshed ? answer(200, {}) : answer(401, null);
      },
    });
    await api.load();
    const duty = join(api.inSession(api.getSession()) as never, () => now, () => 'key');
    duty.open();
    await duty.load();
    await duty.reply('ACCEPTED');
    if (count === 1) assert.match(duty.get().notice, /시간이 지났어요/);
    assert.deepEqual(posts, Array(count).fill('key'));
  }
});

test('필드가 온전하지 않은 취소 알림은 조회만 하게 하고, 온전하면 바로 닫는다', async () => {
  for (const change of [{ event_id: undefined }, { event_id: 7 }, { state_version: 'bad' }, { state_version: 8.5 }, { data: null }, { data: 'x' }, { occurred_at: undefined }, { occurred_at: '언젠가' }, { scope_id: 1 }]) {
    const { server, duty } = setup({ request: null });
    server.current = { ...server.current, duty_status: 'ASSIGNED', trip: TRIP };
    await duty.load();
    server.onGet = async () => {
      throw lost();
    };
    duty.onEvent({ ...event('dispatch.canceled', 8, { trip_id: 'T-1' }), ...change } as never);
    await duty.settled();
    assert.equal(duty.get().current?.trip?.trip_id, 'T-1', JSON.stringify(change));
    duty.onEvent(event('dispatch.canceled', 8, { trip_id: 'T-1' }));
    assert.equal(duty.get().current?.trip ?? null, null, JSON.stringify(change));
  }
});

test('탑승 알림을 받으면 운행을 다시 조회한다', async () => {
  const { server, duty } = setup({ request: null });
  server.current = { ...server.current, duty_status: 'ASSIGNED', trip: TRIP };
  await duty.load();
  server.current = { ...server.current, state_version: 8, trip: { ...TRIP, trip_status: 'IN_PROGRESS' } };
  duty.onEvent(event('boarding.updated', 8, { trip_id: 'T-1' }));
  await duty.settled();
  assert.equal(duty.get().current?.trip?.trip_status, 'IN_PROGRESS');
});

test('서버가 응답 가능 여부와 통제를 아직 주지 않으면 회차와 기한만으로 응답하고, 거절은 DECLINED로 보낸다', async () => {
  const { server, duty } = setup({ request: asked({ can_respond: undefined, is_pickup_blocked: undefined }) });
  await duty.load();
  assert.equal(canReply(duty.get(), NOW), true);
  assert.equal(canReply(duty.get(), Date.parse('2026-12-24T13:04:41Z')), false);
  await duty.reply('REJECTED', 'UNAVAILABLE');
  assert.deepEqual(server.sent[0].body, { version: 1, attempt_no: 1, decision: 'DECLINED', decline_reason: 'UNAVAILABLE' });
});

test('취소되면 근무 상태를 단정하지 않고, 조회한 뒤 대기와 종료를 구분하며 이력의 이유와 시각을 알린다', async () => {
  for (const [status, past, notice] of [
    ['ONLINE', { trip_id: 'T-1', status: 'CANCELED', cancel_reason: 'ALL_PARTIES_CANCELED', canceled_at: '2026-12-24T13:06:00Z' }, /^22:06에 배정이 취소됐어요\. 승객이 모두/],
    ['OFFLINE', { trip_id: 'T-1', status: 'CANCELED', cancel_reason: null, canceled_at: null }, /^배정이 취소됐어요\.$/], ['ONLINE', null, /^배정이 취소됐어요\.$/],
  ] as const) {
    const { server, duty } = setup({ request: null });
    server.current = { ...server.current, duty_status: 'ASSIGNED', trip: TRIP };
    await duty.load();
    server.past = past;
    server.me.shift = status === 'ONLINE' ? SHIFT : null;
    server.current = { ...server.current, duty_status: status, state_version: status === 'ONLINE' ? 8 : null, trip: null };
    duty.onEvent(event('dispatch.canceled', 8, { trip_id: 'T-1' }));
    assert.equal(duty.get().current, null, '조회하기 전에는 영업 중인지 모른다');
    await duty.settled();
    await tick();
    assert.equal(duty.get().current?.duty_status, status);
    assert.match(duty.get().notice, notice);
  }
});

test('취소 알림을 놓쳐도 다시 조회해 운행이 없어졌으면 이력을 확인하고, 끝난 운행이면 취소라고 하지 않는다', async () => {
  for (const status of ['CANCELED', 'COMPLETED']) {
    const { server, duty } = setup({ request: null });
    server.current = { ...server.current, duty_status: 'ASSIGNED', trip: TRIP };
    await duty.load();
    server.past = { trip_id: 'T-1', status, cancel_reason: null, canceled_at: null };
    server.current = { ...server.current, duty_status: 'ONLINE', state_version: 8, trip: null };
    await duty.refresh();
    await tick();
    assert.equal(duty.get().notice, status === 'CANCELED' ? '배정이 취소됐어요.' : '');
  }
});

test('새 요청이나 새 운행이 오면 이전 안내를 지우고, 늦게 온 이력으로 덮지 않는다', async () => {
  const { server, duty } = setup({ request: null });
  server.current = { ...server.current, duty_status: 'ASSIGNED', trip: TRIP };
  await duty.load();
  server.past = { trip_id: 'T-1', status: 'CANCELED', cancel_reason: null, canceled_at: null };
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  server.onGet = async (path) => {
    if (path.startsWith('/driver/trips/')) await gate;
  };
  server.current = { ...server.current, duty_status: 'ONLINE', state_version: 8, trip: null, pending_request: asked({ proposal_id: 'PR-6' }) };
  duty.onEvent(event('dispatch.canceled', 8, { trip_id: 'T-1' }));
  await duty.settled();
  release();
  await tick();
  assert.equal(duty.get().current?.pending_request?.proposal_id, 'PR-6');
  assert.equal(duty.get().notice, '');
});

test('요청이 있는 동안만 마감에 맞춰 3초마다 확인한다', async () => {
  const { server, duty } = setup();
  assert.deepEqual(watchOf(duty.get().current), { every: null, deadline: null });
  await duty.load();
  assert.deepEqual(watchOf(duty.get().current), { every: 3000, deadline: '2026-12-24T13:04:41Z' });
  server.current.pending_request = null;
  await duty.load();
  assert.deepEqual(watchOf(duty.get().current), { every: null, deadline: null });
});

test('이미 답했거나 닫힌 요청은, 뒤늦은 조회에 아직 열려 있어도 다시 띄우지 않는다', async () => {
  for (const how of ['reply', 'event']) {
    const { server, duty } = setup();
    await duty.load();
    const open = structuredClone(server.current);
    if (how === 'reply') await duty.reply('ACCEPTED');
    else duty.onEvent(event('dispatch.request_closed', 6, { proposal_id: 'PR-5', version: 1, attempt_no: 1, reason: 'CALL_CANCELED' }));
    await duty.settled();
    server.current = { ...open, state_version: 6 };
    await duty.load();
    assert.equal(duty.get().current?.pending_request ?? null, null, how);
    server.current = { ...open, state_version: 7, pending_request: asked({ attempt_no: 2 }) };
    await duty.load();
    assert.equal(duty.get().current?.pending_request?.attempt_no, 2, `${how}: 새 회차는 보여 준다`);
  }
});

test('답이 저장됐는지 모른 채 승차 지점이 막혔으면, 풀린 뒤 같은 요청에 다시 답할 수 있다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    server.current = { ...server.current, state_version: 6, pending_request: asked({ is_pickup_blocked: true }) };
    throw lost();
  };
  await duty.reply('ACCEPTED');
  server.current = { ...server.current, state_version: 7, pending_request: asked() };
  await duty.load();
  assert.equal(canReply(duty.get(), NOW), true);
});

test('닫힌 요청이 마감 뒤의 늦은 조회에 남아 있어도 시간이 지났다고 하지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  await duty.reply('REJECTED', 'UNAVAILABLE');
  server.now = Date.parse('2026-12-24T13:04:50Z');
  await duty.load();
  assert.deepEqual([duty.get().current?.pending_request ?? null, duty.get().notice], [null, '']);
});

test('조회한 근무가 내 근무와 다른 동안에는 재전송하지 않고 기다리며, 근무 ID를 주지 않는 서버에서는 전처럼 응답한다', async () => {
  for (const [shift_id, count] of [['S9', 1], [null, 1], ['S1', 2], [undefined, 2]] as const) {
    const { server, duty, accept } = setup();
    await duty.load();
    let left = 1;
    let reads = 0;
    server.onPost = async () => {
      if (!left--) return accept();
      server.current = { ...server.current, shift_id };
      server.onGet = async (path) => {
        if (path !== '/driver/dispatch/current' || count === 2 || ++reads < 10) return;
        assert.equal(canReply({ ...duty.get(), reply: null }, NOW), false);
        server.current = { ...server.current, shift_id: 'S1', state_version: 6, pending_request: null };
      };
      throw new ApiError(503, 'X', '잠시 뒤');
    };
    await duty.reply('ACCEPTED');
    assert.equal(server.sent.length, count, String(shift_id));
  }
});

test('보내는 사이에 근무가 바뀌면, 같은 회차가 남아 있어도 이전 명령을 다시 보내지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    if (server.sent.length > 1) return {};
    server.me = { ...server.me, shift: { ...SHIFT, shift_id: 'S2' } };
    throw lost();
  };
  await duty.reply('ACCEPTED');
  assert.equal(server.sent.length, 1);
});

test('제안·버전·회차가 온전하지 않은 요청에는 응답할 수 없다', async () => {
  for (const wrong of [{ attempt_no: undefined }, { attempt_no: 0 }, { version: undefined }, { version: '1' }, { proposal_id: '' }, { respond_by: 'x' }]) {
    const { server, duty } = setup({ request: asked(wrong as never) });
    await duty.load();
    assert.equal(canReply(duty.get(), NOW), false, JSON.stringify(wrong));
    await duty.reply('ACCEPTED');
    assert.equal(server.sent.length, 0);
  }
});

test('서버가 끝난 요청이라고 답했으면 늦은 조회에 남아 있어도 다시 띄우지 않고, 새 회차는 띄운다', async () => {
  for (const [status, code] of [[409, 'PROPOSAL_CLOSED'], [409, 'STALE_ATTEMPT'], [409, 'STALE_VERSION'], [409, 'ATTEMPT_EXPIRED'], [409, 'RECHECK_FAILED'], [409, 'DECISION_CONFLICT'], [403, 'NOT_REQUESTED_DRIVER'], [404, 'PROPOSAL_NOT_FOUND'],
    [409, 'PROPOSAL_VERSION_CONFLICT'], [409, 'PROPOSAL_ALREADY_CLOSED'], [410, 'PROPOSAL_EXPIRED']] as const) {
    const { server, duty } = setup();
    await duty.load();
    server.onPost = async () => {
      throw new ApiError(status, code, '끝났어요');
    };
    await duty.reply('ACCEPTED');
    await duty.load();
    assert.deepEqual([duty.get().current?.pending_request ?? null, duty.get().notice], [null, '끝났어요'], code);
    server.current = { ...server.current, state_version: 6, pending_request: asked({ attempt_no: 2 }) };
    await duty.load();
    assert.equal(canReply(duty.get(), NOW), true, code);
  }
});

test('끝났다는 답이 아닌 거부면 요청을 남겨 다시 답할 수 있다', async () => {
  for (const [status, code, notice] of [[429, 'TOO_MANY_REQUESTS', '거부'], [409, 'IDEMPOTENCY_KEY_REUSED', '거부'], [404, 'NOT_FOUND', '거부'], [409, 'NOT_RESENT', '']] as const) {
    const { server, duty } = setup();
    await duty.load();
    server.onPost = async () => {
      throw new ApiError(status, code, '거부');
    };
    await duty.reply('ACCEPTED');
    assert.deepEqual([canReply(duty.get(), NOW), duty.get().notice], [true, notice], code);
  }
});

test('닫힘 알림의 내용이 온전하지 않으면 멈추지 않고, 같은 버전의 온전한 알림을 그대로 받는다', async () => {
  for (const request of [null, asked()]) {
    for (const data of [{}, { proposal_id: 'PR-5' }, { proposal_id: 'PR-5', version: 1 }]) {
      const { server, duty } = setup({ request });
      await duty.load();
      server.onGet = async () => {
        throw lost();
      };
      duty.onEvent(event('dispatch.request_closed', 6, data));
      assert.equal(!!duty.get().current?.pending_request, !!request);
      duty.onEvent({ ...event('dispatch.request_closed', 6, closing), event_id: 'other' });
      assert.equal(duty.get().current?.pending_request ?? null, null);
    }
  }
});

test('저장되지 않은 채 막혔다가 풀리면, 아직 열린 요청에 끝났다는 안내를 남기지 않는다', async () => {
  const { server, duty } = setup();
  await duty.load();
  server.onPost = async () => {
    server.current = { ...server.current, pending_request: asked({ is_pickup_blocked: true }) };
    throw new ApiError(503, 'X', '잠시 뒤');
  };
  await duty.reply('ACCEPTED');
  assert.equal(duty.get().notice, '');
  server.current = { ...server.current, pending_request: asked() };
  await duty.load();
  assert.deepEqual([canReply(duty.get(), NOW), duty.get().notice], [true, '']);
});

test('승차 확인은 지금 운행에 남은 일행만 열고, 출발하면 닫는다', () => {
  const party = (call_id: string) => ({ call_id, call_status: 'CONFIRMED', passengers: [{ participant_id: `${call_id}-1`, status: 'WAITING' }] });
  const current = { duty_status: 'ASSIGNED', trip: { ...TRIP, parties: [party('C-1'), party('C-2')] } } as Current;
  assert.equal(partyOf(current, 'T-1', 'C-1')?.call_id, 'C-1');
  assert.equal(partyOf(current, 'T-0', 'C-1'), null);
  assert.equal(partyOf({ ...current, trip: { ...current.trip!, parties: [party('C-2')] } }, 'T-1', 'C-1'), null);
  assert.equal(partyOf({ ...current, trip: null }, 'T-1', 'C-1'), null);
  for (const riding of [{ ...current, duty_status: 'ON_TRIP' }, { ...current, trip: { ...current.trip!, trip_status: 'IN_PROGRESS' } }] as Current[]) assert.deepEqual([isRiding(riding), partyOf(riding, 'T-1', 'C-1')], [true, null]);
  assert.equal(isRiding(current), false);
});

test('일행 인원은 서버가 센 값을 쓰고, 없으면 명단으로 센다', () => {
  const party = { call_id: 'C-1', call_status: 'CONFIRMED', passengers: [{ participant_id: 'P-1', status: 'WAITING' }] };
  assert.deepEqual([countOf({ ...party, passenger_count: 3 }), countOf(party)], [3, 1]);
});

test('온전하지 않은 요청은 화면에 띄울 요청으로 보지 않고 곧 다시 확인하며, 온전해지면 다시 띄운다', async () => {
  const wrong = [{ proposal_id: undefined }, { proposal_id: '' }, { version: undefined }, { attempt_no: 0 }, { respond_by: undefined }, { respond_by: 'x' }, { pickup: null }, { dropoff_areas: null }];
  for (const change of wrong) {
    const { server, duty } = setup({ request: asked(change as never) });
    await duty.load();
    const { current } = duty.get();
    assert.deepEqual([requestOf(current), watchOf(current).every, watchOf(current).deadline], [null, 3000, null], JSON.stringify(change));
    server.current = { ...server.current, pending_request: asked() };
    await duty.load();
    assert.equal(requestOf(duty.get().current)?.proposal_id, 'PR-5');
    assert.equal(canReply(duty.get(), NOW), true);
  }
});

test('다른 근무의 조회는 표시와 응답을 보류하고, 그 순번을 내 근무에 섞지 않아 다시 맞으면 바로 복구한다', async () => {
  for (const other of [1, 5, 9]) {
    const { server, duty } = setup();
    server.current = { ...server.current, shift_id: 'S1', state_version: 1 };
    await duty.load();
    const right = server.current;
    server.current = { ...right, shift_id: 'S2', state_version: other, pending_request: null };
    await duty.load();
    assert.deepEqual([duty.get().current, canReply(duty.get(), NOW), !!duty.get().error], [null, false, true]);
    server.current = right;
    await duty.load();
    assert.deepEqual([canReply(duty.get(), NOW), duty.get().error], [true, ''], String(other));
  }
});

test('한 번만 다른 근무로 읽혔으면 이어서 다시 읽어 바로 맞춘다', async () => {
  const { server, duty } = setup();
  server.current = { ...server.current, shift_id: 'S1', state_version: 1 };
  await duty.load();
  const right = server.current;
  server.current = { ...right, shift_id: 'S2', state_version: 5, pending_request: null };
  server.onGet = async (path) => {
    if (path === '/driver/dispatch/current') server.current = right;
  };
  await duty.load();
  assert.deepEqual([canReply(duty.get(), NOW), duty.get().error], [true, '']);
});
