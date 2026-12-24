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
