import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createApi } from '../../../../packages/shared/src/api.ts';
import { endShift, standingOf } from './controls.ts';
import { createReporter } from '../location/reporter.ts';
import { createDuty } from './duty.ts';

const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;
type Sent = { key: string | null; body: unknown; token: string | null };

/** 실제 요청 모듈과 근무 상태를 쓰고 서버 응답만 흉내 낸다. */
function setup() {
  const server = {
    current: {} as Record<string, unknown>,
    me: {} as Record<string, unknown>,
    failRead: false,
    shift: 'S1' as string | null,
    sent: [] as Sent[],
    /** 다음 종료 요청의 처리. 기본은 성공이다. */
    onEnd: null as null | (() => Promise<Response> | Response),
    end(shift_id: string) {
      server.shift = null;
      return reply({ shift_id, duty_status: 'OFFLINE' });
    },
  };
  const reply = (data: unknown, status = 200, code = 'ERR') =>
    new Response(JSON.stringify({ data, error: status < 300 ? null : code, message: '실패', timestamp: '2026-12-29T00:00:00Z' }), { status });
  const fake = (async (url: string, init: RequestInit) => {
    const headers = init.headers as Record<string, string>;
    if (url.endsWith('/driver/auth/tokens')) return reply({ access_token: 'new', refresh_token: 'r2' });
    if (server.failRead && init.method === 'GET') throw new Error('lost');
    if (url.endsWith('/driver/auth/me'))
      return reply({ driver_id: 'D1', shift: server.shift && { shift_id: server.shift, duty_status: 'ONLINE' }, ...server.me });
    if (url.endsWith('/driver/dispatch/current'))
      return reply({ shift_id: server.shift, duty_status: server.shift ? 'ONLINE' : 'OFFLINE', state_version: server.shift ? 1 : null, pending_request: null, trip: null, ...server.current });
    assert.equal(url, '/api/v1/driver/shifts/current/end');
    assert.equal(init.method, 'POST');
    const body = init.body ? JSON.parse(init.body as string) : undefined;
    server.sent.push({ key: headers['Idempotency-Key'] ?? null, body, token: headers.Authorization ?? null });
    return server.onEnd ? server.onEnd() : server.end((body as { shift_id: string } | undefined)?.shift_id ?? '');
  }) as typeof fetch;
  const api = createApi({ app: 'driver', baseUrl: '', fetch: fake, store: { read: async () => ({ access_token: 'old', refresh_token: 'r1' }), write: async () => {} } });
  async function open() {
    await api.load();
    const duty = createDuty(api.inSession(api.getSession()));
    duty.open();
    await duty.load();
    return { duty, finish: (shiftId: string) => endShift(duty, api.inSession(api.getSession()), shiftId, () => crypto.randomUUID()) };
  }
  return { server, api, open, reply };
}

test('지금 근무 ID를 본문에 담고 멱등 키를 붙여 종료한다', async () => {
  const { server, open } = setup();
  const { duty, finish } = await open();
  await finish('S1');
  assert.equal(server.sent.length, 1);
  assert.match(server.sent[0].key!, uuid);
  assert.equal(server.sent[0].token, 'Bearer old');
  assert.deepEqual(server.sent[0].body, { shift_id: 'S1' });
  assert.equal(duty.get().me?.shift, null);
});

test('처리되지 않은 채 응답이 끊기면 다시 눌렀을 때 같은 키와 근무 ID를 보낸다', async () => {
  const { server, open } = setup();
  const { finish } = await open();
  server.onEnd = () => Promise.reject(new Error('lost'));
  await assert.rejects(finish('S1'), { code: 'NETWORK' });
  server.onEnd = null;
  await finish('S1');
  assert.equal(server.sent.length, 2);
  assert.deepEqual(server.sent[1], server.sent[0]);
  assert.deepEqual(server.sent[0].body, { shift_id: 'S1' });
  assert.match(server.sent[0].key!, uuid);
});

test('처리된 뒤 응답이 끊기면 다시 조회해 영업 종료를 반영하고 또 보내지 않는다', async () => {
  const { server, open } = setup();
  const { duty, finish } = await open();
  server.onEnd = () => {
    server.shift = null;
    return Promise.reject(new Error('lost'));
  };
  await finish('S1');
  assert.equal(duty.get().me?.shift, null);
  await assert.rejects(finish('S1'), { code: 'STALE_SHIFT' });
  assert.equal(server.sent.length, 1);
});

test('근무가 새로 바뀌었으면 옛 종료 명령을 보내지 않는다', async () => {
  const { server, open } = setup();
  const { duty, finish } = await open();
  server.shift = 'S2';
  await assert.rejects(finish('S1'), { code: 'STALE_SHIFT' });
  assert.equal(server.sent.length, 0);
  assert.equal(duty.get().me?.shift?.shift_id, 'S2');
});

test('새 근무의 종료는 새 키를 쓴다', async () => {
  const { server, open } = setup();
  const { duty, finish } = await open();
  await finish('S1');
  server.shift = 'S2';
  await duty.load();
  await finish('S2');
  assert.equal(server.sent.length, 2);
  assert.notEqual(server.sent[0].key, server.sent[1].key);
});

test('옛 근무의 응답이 늦게 와도 새 근무를 지우지 않는다', async () => {
  const { server, open, reply } = setup();
  const { duty, finish } = await open();
  server.onEnd = () => {
    server.shift = 'S2';
    return reply({ shift_id: 'S1', duty_status: 'OFFLINE' });
  };
  await finish('S1');
  assert.equal(duty.get().me?.shift?.shift_id, 'S2');
});

test('인증을 갱신한 뒤에도 종료 요청은 자동으로 다시 보내지 않는다', async () => {
  const { server, open, reply } = setup();
  const { finish } = await open();
  server.onEnd = () => reply(null, 401);
  await assert.rejects(finish('S1'), { code: 'NOT_RESENT' });
  assert.equal(server.sent.length, 1);
});

test('계정이 바뀐 뒤에는 이전 화면의 종료 명령을 보내지 않는다', async () => {
  const { server, api, open } = setup();
  const { finish } = await open();
  await api.setTokens({ access_token: 'other', refresh_token: 'r9' });
  await assert.rejects(finish('S1'));
  assert.equal(server.sent.length, 0);
});

test('조회 중 연타와 전송 중 재진입을 같은 명령으로 처리한다', async () => {
  const { server, open } = setup();
  const { finish } = await open();
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  let sent!: () => void;
  const started = new Promise<void>(resolve => { sent = resolve; });
  server.onEnd = async () => { sent(); await hold; return server.end('S1'); };
  const first = finish('S1');
  const second = finish('S1');
  await started;
  const third = finish('S1');
  release();
  await Promise.all([first, second, third]);
  assert.equal(server.sent.length, 1);
});

test('근무 식별 불가·진행 중 운행·응답 대기·조회 실패에서는 전송하지 않는다', async () => {
  for (const current of [{ shift_id: undefined }, { trip: {} }, { pending_request: { can_respond: false } }, { trip: undefined }, null]) {
    const { server, open } = setup();
    const { finish } = await open();
    server.current = current ?? {};
    server.failRead = !current;
    await assert.rejects(finish('S1'));
    assert.equal(server.sent.length, 0);
  }
});

test('성공 응답 뒤 재조회 실패나 과거 ONLINE 조회로 이전 근무가 살아나지 않는다', async () => {
  const { server, open, reply } = setup();
  const { duty, finish } = await open();
  server.onEnd = () => { server.failRead = true; return reply({ shift_id: 'S1', duty_status: 'OFFLINE' }); };
  await assert.rejects(finish('S1'));
  server.failRead = false;
  await duty.load();
  assert.equal(duty.get().me?.shift, null);
  assert.ok(duty.get().error);
  server.shift = 'S2';
  await duty.load();
  assert.equal(duty.get().me?.shift?.shift_id, 'S2');
});

test('다른 근무의 성공 응답으로 현재 근무를 지우지 않는다', async () => {
  const { server, open, reply } = setup();
  const { duty, finish } = await open();
  server.onEnd = () => reply({ shift_id: 'S2', duty_status: 'OFFLINE' });
  await assert.rejects(finish('S1'));
  assert.equal(duty.get().me?.shift?.shift_id, 'S1');
});

test('종료 직후 늦은 위치 표본을 전송하지 않는다', async () => {
  const { open } = setup();
  const { duty, finish } = await open();
  let time = Date.now();
  let sent = 0;
  const reporter = createReporter({
    current: () => ({ shiftId: duty.get().me?.shift?.shift_id, duty: duty.get().current?.duty_status ?? 'OFFLINE' }),
    now: () => time, phoneNow: () => time, send: () => { sent++; return true; },
    saved: { read: () => 0, write: () => true },
  });
  reporter.begin('S1');
  const fix = () => {
    time += 30000;
    reporter.push({ lat: 37, lng: 127, accuracy: 8, time });
  };
  fix();
  assert.equal(sent, 1);
  await finish('S1');
  fix();
  assert.equal(sent, 1);
});

test('종료와 조회가 모두 끊겨도 상태 확인 뒤 같은 명령을 유지한다', async () => {
  const { server, open } = setup();
  const { duty, finish } = await open();
  server.onEnd = () => { server.failRead = true; throw new Error('lost'); };
  await assert.rejects(finish('S1'), { code: 'NETWORK' });
  assert.ok(duty.get().error);
  assert.equal(server.sent.length, 1);
  server.failRead = false;
  await duty.load();
  server.onEnd = null;
  await finish('S1');
  assert.equal(server.sent.length, 2);
  assert.deepEqual(server.sent[1], server.sent[0]);
});

test('서버가 명시적으로 거절한 뒤 새 확인은 새 키를 쓴다', async () => {
  for (const code of ['SHIFT_NOT_ACTIVE', 'ACTIVE_TRIP_EXISTS', 'REQUEST_PENDING']) {
    const { server, open, reply } = setup();
    const { finish } = await open();
    server.onEnd = () => reply(null, 409, code);
    await assert.rejects(finish('S1'), { code });
    assert.equal(server.sent.length, 1);
    server.onEnd = null;
    await finish('S1');
    assert.notEqual(server.sent[0].key, server.sent[1].key);
  }
});

test('종료 전송 중 새 근무가 확인되면 이전 성공으로 잠시라도 새 근무를 지우지 않는다', async () => {
  const { server, open, reply } = setup();
  const { duty, finish } = await open();
  const seen: (string | undefined)[] = [];
  server.onEnd = async () => {
    server.shift = 'S2';
    await duty.sync();
    duty.subscribe(() => seen.push(duty.get().me?.shift?.shift_id));
    return reply({ shift_id: 'S1', duty_status: 'OFFLINE' });
  };
  await finish('S1');
  assert.ok(seen.length > 0 && seen.every(id => id === 'S2'));
});

/** 위치 보고를 실제 모듈로 돌려 보낸 근무를 적는다. */
function gps(duty: ReturnType<typeof createDuty>) {
  let time = Date.now();
  const sent: (string | undefined)[] = [];
  const shiftId = () => duty.get().me?.shift?.shift_id;
  const reporter = createReporter({
    current: () => ({ shiftId: shiftId(), duty: duty.get().current?.duty_status ?? 'OFFLINE' }),
    now: () => time, phoneNow: () => time, send: () => { sent.push(shiftId()); return true; },
    saved: { read: () => 0, write: () => true },
  });
  return { sent, fix(id: string) {
    reporter.begin(id);
    time += 30000;
    reporter.push({ lat: 37, lng: 127, accuracy: 8, time });
  } };
}

/** 과거 S1 응답이 와도 살아나지 않고 위치를 보내지 않는지 본다. */
async function assertStaleIgnored(server: ReturnType<typeof setup>['server'], duty: ReturnType<typeof createDuty>) {
  const before = duty.get().me?.shift?.shift_id;
  const location = gps(duty);
  server.shift = 'S1';
  await duty.load();
  location.fix('S1');
  assert.equal(duty.get().me?.shift?.shift_id, before);
  assert.ok(!location.sent.includes('S1'));
}

test('응답이 끊긴 뒤 조회로 종료가 확정되면 과거 ONLINE 조회로 살아나지 않는다', async () => {
  for (const reloadFails of [false, true]) {
    const { server, open } = setup();
    const { duty, finish } = await open();
    server.onEnd = () => {
      server.shift = null;
      server.failRead = reloadFails;
      throw new Error('lost');
    };
    await finish('S1').catch(() => {});
    server.failRead = false;
    await duty.load();
    await assertStaleIgnored(server, duty);
    await assert.rejects(finish('S1'), { code: 'STALE_SHIFT' });
    assert.equal(server.sent.length, 1);
  }
});

test('새 근무가 먼저 확인돼도 끝난 근무는 살아나지 않고 새 근무 위치는 보낸다', async () => {
  for (const isLost of [false, true]) {
    const { server, open, reply } = setup();
    const { duty, finish } = await open();
    server.onEnd = async () => {
      server.shift = 'S2';
      await duty.sync();
      if (isLost) throw new Error('lost');
      return reply({ shift_id: 'S1', duty_status: 'OFFLINE' });
    };
    await finish('S1');
    await assertStaleIgnored(server, duty);
    server.shift = 'S2';
    await duty.load();
    const location = gps(duty);
    location.fix('S2');
    assert.deepEqual(location.sent, ['S2']);
    assert.equal(duty.get().error, '');
  }
});

test('종료 결과가 확정되기 전의 상충 조회는 영업 시작을 열지 않고 키를 지킨다', async () => {
  const offline = { duty_status: 'OFFLINE', shift_id: null, state_version: null };
  const cases = [
    { d1: null, current: { ...offline, shift_id: 'S1' } },
    { d1: null, current: { ...offline, pending_request: undefined } },
    { d1: null, current: { ...offline, trip: {} } },
    { d1: 'S1', current: offline },
  ];
  for (const { d1, current } of cases) {
    const { server, open } = setup();
    const { duty, finish } = await open();
    server.onEnd = () => {
      server.shift = d1;
      server.current = current;
      throw new Error('lost');
    };
    await assert.rejects(finish('S1'));
    const { me, current: shown, error } = duty.get();
    assert.ok(error, '다시 조회할 수 있게 오류를 남긴다');
    assert.ok(!me || !shown || !!me.shift, '영업 시작 화면이 열리면 안 된다');

    server.shift = 'S1';
    server.current = {};
    server.onEnd = null;
    await duty.load();
    await finish('S1');
    assert.deepEqual(server.sent[1], server.sent[0]);
  }
});

test('서버가 받지 못하는 근무 ID는 전송하지 않는다', async () => {
  for (const [id, count] of [['x'.repeat(51), 0], ['S\0', 0], ['   ', 0], ['x'.repeat(50), 1]] as const) {
    const { server, open } = setup();
    server.shift = id;
    const { finish } = await open();
    await finish(id).catch(() => {});
    assert.equal(server.sent.length, count);
  }
});

const offline = { duty_status: 'OFFLINE', shift_id: null, state_version: null };

test('D1의 근무가 누락되거나 잘못되면 종료로 확정하지 않고 정상 조회로 돌아온다', async () => {
  const cases = [
    { me: { shift: undefined }, current: offline },
    { me: { shift: {} }, current: offline },
    { me: { shift: { shift_id: '' } }, current: offline },
    { me: { shift: { shift_id: 'S2', duty_status: 'ONLINE' } }, current: { shift_id: 'S1' } },
    { me: { shift: { shift_id: 'S2', duty_status: 'ONLINE' } }, current: { shift_id: undefined } },
  ];
  for (const { me, current } of cases) {
    const { server, open } = setup();
    const { duty, finish } = await open();
    server.onEnd = () => {
      server.me = me;
      server.current = current;
      throw new Error('lost');
    };
    await assert.rejects(finish('S1'));
    const shown = duty.get();
    assert.ok(shown.error);
    assert.ok(!shown.me || !shown.current || !!shown.me.shift, '영업 시작 화면이 열리면 안 된다');

    server.me = {};
    server.current = {};
    server.onEnd = null;
    await duty.load();
    assert.equal(duty.get().error, '');
    assert.equal(duty.get().me?.shift?.shift_id, 'S1');
    const location = gps(duty);
    location.fix('S1');
    assert.deepEqual(location.sent, ['S1']);
    await finish('S1');
    assert.deepEqual(server.sent[1], server.sent[0]);
  }
});

test('409 거절 뒤에 확인한 근무 전환도 과거 S1을 막는다', async () => {
  for (const [next, isFirst] of [['S2', true], ['S2', false], [null, true], [null, false]] as const) {
    const { server, open, reply } = setup();
    const { duty, finish } = await open();
    server.onEnd = async () => {
      server.shift = next;
      if (isFirst) await duty.sync();
      else server.failRead = true;
      return reply(null, 409, 'SHIFT_NOT_ACTIVE');
    };
    await finish('S1').catch(() => {});
    server.failRead = false;
    await duty.load();
    await assertStaleIgnored(server, duty);
    await assert.rejects(finish('S1'), { code: 'STALE_SHIFT' });
    assert.equal(server.sent.length, 1);
    server.shift = next;
    await duty.load();
    assert.equal(duty.get().error, '');
    assert.equal(duty.get().me?.shift?.shift_id, next ?? undefined);
  }
});

test('409 직후의 상충 조회는 재조회만 허용하고 409만으로 종료 처리하지 않는다', async () => {
  const { server, open, reply } = setup();
  const { duty, finish } = await open();
  server.onEnd = () => {
    server.shift = null;
    server.current = { ...offline, shift_id: 'S1' };
    return reply(null, 409, 'SHIFT_NOT_ACTIVE');
  };
  await assert.rejects(finish('S1'));
  const shown = duty.get();
  assert.ok(shown.error);
  assert.ok(!shown.me || !shown.current || !!shown.me.shift);
  server.shift = 'S1';
  server.current = {};
  server.onEnd = null;
  await duty.load();
  assert.equal(duty.get().me?.shift?.shift_id, 'S1');
  await finish('S1');
  assert.equal(server.sent.length, 2);
  assert.notEqual(server.sent[0].key, server.sent[1].key);
});

test('기사 ID나 새 근무 상태가 빠지거나 다르면 종료를 확정하지 않는다', async () => {
  const s2 = { shift_id: 'S2', duty_status: 'ONLINE' };
  const next = { shift_id: 'S2' };
  const cases = [
    { me: { driver_id: undefined, shift: null }, current: offline },
    { me: { driver_id: 'D2', shift: null }, current: offline },
    { me: { driver_id: 'D2', shift: s2 }, current: next },
    { me: { driver_id: undefined, shift: s2 }, current: next },
    { me: { shift: { shift_id: 'S2' } }, current: next },
    { me: { shift: s2 }, current: { ...next, duty_status: undefined } },
  ];
  for (const { me, current } of cases) {
    const { server, open } = setup();
    const { duty, finish } = await open();
    const location = gps(duty);
    server.onEnd = () => {
      server.me = me;
      server.current = current;
      throw new Error('lost');
    };
    await assert.rejects(finish('S1'));
    const shown = duty.get();
    assert.ok(shown.error);
    assert.ok(!shown.me || !shown.current || !!shown.me.shift, '영업 시작 화면이 열리면 안 된다');
    location.fix('S2');
    assert.ok(!location.sent.includes('S2'));

    server.me = {};
    server.current = {};
    server.onEnd = null;
    await duty.load();
    assert.equal(duty.get().error, '');
    assert.equal(duty.get().me?.shift?.shift_id, 'S1');
    location.fix('S1');
    assert.equal(location.sent.at(-1), 'S1');
    await finish('S1');
    assert.deepEqual(server.sent[1], server.sent[0]);
  }
});

test('영업 상태는 근무와 배차 조회가 서로 맞을 때만 확인된 것으로 본다', () => {
  const me = (duty_status: string | null) => ({ driver_id: 'D1', shift: duty_status && { shift_id: 'S1', duty_status } }) as never;
  const current = (duty_status: string) => ({ duty_status }) as never;
  const of = (one: never, two: never, error = '') => standingOf({ me: one, current: two, error });
  assert.equal(of(me('ONLINE'), current('ONLINE')), 'ONLINE');
  assert.equal(of(me(null), current('OFFLINE')), 'OFFLINE');
  assert.equal(of(me('ONLINE'), current('ONLINE'), '조회 실패'), 'UNKNOWN');
  assert.equal(of(me('ONLINE'), null as never), 'UNKNOWN');
  assert.equal(of(me('ONLINE'), current('OFFLINE')), 'UNKNOWN');
  assert.equal(of(me('ASSIGNED'), current('ASSIGNED')), 'UNKNOWN');
});
