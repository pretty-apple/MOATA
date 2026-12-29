import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError, createApi, type Tokens } from './api.ts';

const json = (status: number, data: unknown, error: string | null = null) =>
  new Response(JSON.stringify({ status_code: status, message: '안내', data, error }), { status });
const tokens = (n: number): Tokens => ({ access_token: `a${n}`, refresh_token: `r${n}` });

function setup(refresh: (body: { refresh_token: string }) => Response | Promise<Response>, saved: Tokens | null = tokens(1)) {
  let release = () => {};
  const gate = new Promise<void>((done) => (release = done));
  const state = { release, good: 'a2', saved, refreshes: 0, sent: [] as { url: string; init: RequestInit }[] };
  const api = createApi({
    app: 'customer',
    baseUrl: 'http://api',
    store: {
      read: async () => state.saved,
      write: async (value) => void (state.saved = value),
    },
    fetch: async (url, init) => {
      state.sent.push({ url: String(url), init: init! });
      if (String(url).endsWith('/auth/tokens')) {
        state.refreshes++;
        return refresh(JSON.parse(String(init!.body)));
      }
      const auth = (init!.headers as Record<string, string>).Authorization;
      if (String(url).endsWith('/slow')) await gate;
      return auth === `Bearer ${state.good}` ? json(200, 'ok') : json(401, null, 'UNAUTHORIZED');
    },
  });
  return { api, state };
}

test('401이면 한 번 갱신하고 다시 보낸다. 동시에 난 401은 갱신 하나를 같이 기다린다', async () => {
  const { api, state } = setup(async () => json(200, tokens(2)));
  await api.load();
  assert.deepEqual(await Promise.all([api.request('GET', '/x'), api.request('GET', '/y')]), ['ok', 'ok']);
  assert.equal(state.refreshes, 1);
  assert.deepEqual(state.saved, tokens(2));
});

test('늦게 온 401은 이미 새로 받은 토큰으로 다시 보내기만 한다', async () => {
  const { api, state } = setup(async () => json(200, tokens(2)));
  await api.load();
  const slow = api.request('GET', '/slow');
  await api.request('GET', '/x');
  state.release();
  assert.equal(await slow, 'ok');
  assert.equal(state.refreshes, 1);
});

test('갱신 토큰이 거절되면 로그아웃한다', async () => {
  const { api, state } = setup(async () => json(401, null, 'INVALID_REFRESH_TOKEN'));
  await api.load();
  let seen: Tokens | null = api.getTokens();
  api.subscribe(() => (seen = api.getTokens()));
  await assert.rejects(api.request('GET', '/x'), (e: ApiError) => e.status === 401);
  assert.equal(state.saved, null);
  assert.equal(seen, null);
});

test('갱신하다 통신이 끊기거나 서버가 아프면 로그아웃하지 않는다', async () => {
  for (const refresh of [async () => Promise.reject(new TypeError('offline')), async () => json(502, null, 'BAD_GATEWAY')]) {
    const { api, state } = setup(refresh);
    await api.load();
    await assert.rejects(api.request('GET', '/x'), ApiError);
    assert.deepEqual(state.saved, tokens(1));
  }
});

test('갱신을 기다리는 사이에 로그아웃하면 로그인 상태로 되돌리지 않는다', async () => {
  let answer = (_: Response) => {};
  let asked = () => {};
  const started = new Promise<void>((done) => (asked = done));
  const { api, state } = setup(() => new Promise((done) => ((answer = done), asked())));
  await api.load();
  const request = api.request('GET', '/x');
  await started;
  await api.setTokens(null);
  answer(json(200, tokens(2)));
  await assert.rejects(request, ApiError);
  assert.equal(state.saved, null);
});

test('답을 기다리는 사이에 다른 계정으로 로그인하면 그 계정으로 다시 보내지 않는다', async () => {
  const { api, state } = setup(async () => json(200, tokens(2)));
  await api.load();
  const slow = api.request('POST', '/slow');
  await api.setTokens(tokens(2));
  state.release();
  await assert.rejects(slow, (e: ApiError) => e.status === 401);
  assert.equal(state.sent.length, 1);
});

test('로그인하지 않는 요청은 토큰을 보내지 않고 갱신도 하지 않는다', async () => {
  const { api, state } = setup(async () => json(200, tokens(2)));
  await api.load();
  await assert.rejects(api.request('POST', '/login', { auth: false, body: { a: 1 } }), (e: ApiError) => e.code === 'UNAUTHORIZED' && e.message === '안내');
  assert.equal(state.refreshes, 0);
  assert.equal((state.sent[0].init.headers as Record<string, string>).Authorization, undefined);
});

test('응답이 JSON이 아니어도 ApiError로 알린다', async () => {
  const api = createApi({
    app: 'customer', baseUrl: '', store: { read: async () => null, write: async () => {} },
    fetch: async () => new Response('<html>502</html>', { status: 502 }),
  });
  await assert.rejects(api.request('GET', '/x', { auth: false }), (e: ApiError) => e.status === 502 && e.message.length > 0);
});

test('파일은 JSON으로 바꾸지 않고 형식도 직접 적지 않는다', async () => {
  const { api, state } = setup(async () => json(200, tokens(2)), tokens(2));
  await api.load();
  const body = new FormData();
  await api.request('POST', '/files', { body });
  assert.equal(state.sent[0].init.body, body);
  assert.equal((state.sent[0].init.headers as Record<string, string>)['Content-Type'], undefined);
});

test('응답에 적힌 서버 시각으로 시계를 맞춘다', async () => {
  const api = createApi({
    app: 'customer', baseUrl: '', store: { read: async () => null, write: async () => {} },
    fetch: async () => new Response(JSON.stringify({ timestamp: '2026-12-24T13:04:00Z', message: '', data: null, error: 'X' }), { status: 409 }),
  });
  assert.equal(api.clock.now(), null);
  await assert.rejects(api.request('GET', '/x', { auth: false }), ApiError);
  const ahead = api.clock.now()! - Date.parse('2026-12-24T13:04:00Z');
  assert.ok(ahead >= 1000 && ahead < 2000);
});

test('로그인마다 세션 번호가 바뀌고, 토큰 갱신에는 그대로다', async () => {
  const { api } = setup(async () => json(200, tokens(2)));
  await api.load();
  const first = api.getSession();
  await api.request('GET', '/x');
  assert.deepEqual(api.getTokens(), tokens(2));
  assert.equal(api.getSession(), first);
  await api.setTokens(tokens(3));
  assert.notEqual(api.getSession(), first);
});

test('세션에 묶인 요청은 계정이 바뀌면 늦은 성공도 버리고, 새 계정의 토큰으로 보내지 않는다', async () => {
  const { api, state } = setup(async () => json(200, tokens(2)));
  await api.setTokens(tokens(2));
  const request = api.inSession(api.getSession());
  assert.equal(await request('GET', '/x'), 'ok');
  const slow = request('GET', '/slow');
  await api.setTokens(tokens(9));
  state.release();
  const isGone = (e: ApiError) => e.code === 'SESSION_CHANGED' && e.status === 401;
  await assert.rejects(slow, isGone);
  const { length } = state.sent;
  await assert.rejects(request('POST', '/x'), isGone);
  assert.equal(state.sent.length, length);
});

test('토큰을 갱신하는 사이에 유효하지 않게 된 명령은 다시 보내지 않는다', async () => {
  for (const [isValid, count] of [[true, 2], [false, 1]] as const) {
    let isRefreshed = false;
    const { api, state } = setup(async () => {
      isRefreshed = true;
      return json(200, tokens(2));
    });
    await api.load();
    const sent = api.request('POST', '/x', { idempotencyKey: 'k', canResend: () => isRefreshed && isValid });
    if (isValid) assert.equal(await sent, 'ok');
    else await assert.rejects(sent, (e: ApiError) => e.code === 'NOT_RESENT' && e.status === 409);
    assert.equal(state.sent.filter((s) => s.url.endsWith('/x')).length, count);
    assert.deepEqual(api.getTokens(), tokens(2));
  }
});

/** 요청마다 멈춰 두고 원하는 순서로 답하는 서버. */
function manual(read: () => Promise<Tokens | null> = async () => tokens(1), app: 'customer' | 'driver' = 'customer') {
  const waiting: { path: string; body: any; auth?: string; answer: (response: Response) => void }[] = [];
  const api = createApi({
    app, baseUrl: '', store: { read, write: async () => {} },
    fetch: (url, init) => new Promise((answer) => waiting.push({ path: String(url).replace('/api/v1', ''), body: init!.body && JSON.parse(String(init!.body)), auth: new Headers(init!.headers).get('Authorization') ?? undefined, answer })),
  });
  const next = async (path: string, auth?: string) => {
    for (let i = 0; i < 20; i++) {
      const at = waiting.findIndex((w) => w.path === path && (!auth || w.auth === `Bearer ${auth}`));
      if (at >= 0) return waiting.splice(at, 1)[0];
      await new Promise((done) => setImmediate(done));
    }
    throw new Error(`오지 않은 요청: ${path}`);
  };
  return { api, next, waiting };
}

test('답을 기다리는 사이에 계정이 바뀌면 일반 요청의 늦은 성공도 버리고 시계도 맞추지 않는다', async () => {
  for (const to of [tokens(2), null]) {
    const { api, next } = manual();
    await api.load();
    const late = api.request('GET', '/calls/A');
    const asked = await next('/calls/A');
    await api.setTokens(to);
    asked.answer(new Response(JSON.stringify({ data: 'A의 제안', error: null, timestamp: '2026-12-24T13:04:41Z' })));
    await assert.rejects(late, (e: ApiError) => e.code === 'SESSION_CHANGED');
    assert.equal(api.clock.now(), null);
  }
});

test('호출 방식 전환의 성공만 시계를 맞추지 않아, 늦게 받은 처음 응답이 시계를 뒤로 돌리지 않는다', async () => {
  const stamped = (status: number, timestamp: string) =>
    new Response(JSON.stringify({ timestamp, message: '안내', data: 'ok', error: status < 400 ? null : 'X' }), { status });
  const { api, next } = manual();
  await api.load();
  const ask = async (method: 'GET' | 'POST', path: string, status: number, timestamp: string) => {
    const asking = api.request(method, path).catch((e) => e);
    (await next(path)).answer(stamped(status, timestamp));
    return asking;
  };
  const isNear = (at: string) => {
    const ahead = api.clock.now()! - Date.parse(at);
    return ahead >= 1000 && ahead < 3000;
  };
  const [first, late] = ['2026-12-24T13:04:00Z', '2026-12-24T13:14:00Z'];

  assert.equal(await ask('POST', '/customer/calls/A/conversions', 201, first), 'ok');
  assert.equal(api.clock.now(), null);
  await ask('GET', '/customer/calls/A/conversion-estimates?target_mode=SOLO', 200, late);
  assert.ok(isNear(late));
  assert.equal(await ask('POST', '/customer/calls/A/conversions', 201, first), 'ok');
  assert.ok(isNear(late), '10분 전의 처음 응답을 다시 받아도 그대로다');

  // 거절은 저장하지 않아 늘 지금 시각이다. 다른 주소와 방식은 전과 같이 맞춘다
  for (const [method, path, status] of [
    ['POST', '/customer/calls/A/conversions', 409], ['GET', '/customer/calls/A/conversions', 200], ['POST', '/customer/calls/A/conversions/x', 201],
    ['POST', '/customer/calls/A/cancellations', 200], ['POST', '/customer/calls', 201], ['GET', '/customer/calls/B', 200],
  ] as const) {
    api.clock.reset();
    await ask(method, path, status, late);
    assert.ok(isNear(late), `${method} ${path} ${status}`);
  }
});

test('이전 계정의 갱신이 끝나지 않아도 새 계정은 자기 토큰을 한 번 갱신한다', async () => {
  for (const app of ['customer', 'driver'] as const)
    for (const isBFirst of [true, false])
      for (const status of [200, 403, 503]) {
        const { api, next, waiting } = manual(undefined, app);
        const path = `/${app}/auth/tokens`;
        await api.load();
        const a = api.request('GET', '/x').catch((e) => e);
        (await next('/x')).answer(json(401, null, 'UNAUTHORIZED'));
        const refreshA = await next(path);
        await api.setTokens(tokens(5));
        const b = [api.request('GET', '/x'), api.request('GET', '/y')];
        for (const at of ['/x', '/y']) (await next(at, 'a5')).answer(json(401, null, 'UNAUTHORIZED'));
        const refreshB = await next(path);
        assert.equal(refreshB.body.refresh_token, 'r5');
        const endA = () => refreshA.answer(status === 200 ? json(200, tokens(2)) : json(status, null, 'X'));
        if (!isBFirst) {
          endA();
          await a;
          const c = api.request('GET', '/z');
          (await next('/z', 'a5')).answer(json(401, null, 'UNAUTHORIZED'));
          b.push(c);
          await new Promise((done) => setImmediate(done));
          assert.equal(waiting.length, 0, 'A가 끝나도 B의 진행 중인 갱신을 함께 기다린다');
        }
        refreshB.answer(json(200, tokens(6)));
        for (const at of ['/x', '/y', ...(isBFirst ? [] : ['/z'])]) (await next(at, 'a6')).answer(json(200, 'ok'));
        assert.deepEqual([...new Set(await Promise.all(b))], ['ok']);
        if (isBFirst) endA();
        assert.ok((await a) instanceof ApiError);
        assert.deepEqual(api.getTokens(), tokens(6));
        assert.equal(waiting.length, 0);
      }
});

test('저장된 로그인을 읽는 사이에 로그인하거나 로그아웃하면 옛 값으로 덮지 않는다', async () => {
  for (const to of [tokens(2), null]) {
    let release = (_: Tokens | null) => {};
    const { api } = manual(() => new Promise((done) => (release = done)));
    const loading = api.load();
    await api.setTokens(to);
    release(tokens(1));
    await loading;
    assert.deepEqual(api.getTokens(), to);
  }
});
