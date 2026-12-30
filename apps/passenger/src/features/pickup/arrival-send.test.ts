import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createApi } from '../../../../packages/shared/src/api.ts';
import { createArrivalSender, needsRecheck } from './arrival-send.ts';

const NOW = Date.parse('2026-12-29T07:00:00.500Z');

type Sent = { url: string; key: string | null; body: { type: string; expected_arrival_at?: string } };

/** 실제 요청 모듈을 쓰고 서버 응답만 흉내 낸다. */
function setup() {
  const server = { onRefresh: () => {}, sent: [] as Sent[], onPost: null as null | ((body: Sent['body']) => Response | Promise<Response>) };
  const reply = (data: unknown, status = 201, code = 'ERR') =>
    new Response(JSON.stringify({ data, error: status < 300 ? null : code, message: code, timestamp: '2026-12-29T07:00:00Z' }), { status });
  /** 서버처럼 시각을 초 단위로 돌려준다. */
  const ok = (body: Sent['body'], over: object = {}) => reply({
    arrival_update_id: 'AU-1', type: body.type, sent_at: '2026-12-29T07:00:00Z',
    expected_arrival_at: body.expected_arrival_at ? body.expected_arrival_at.replace(/\.\d+Z$/, 'Z') : null, ...over,
  });
  const api = createApi({ app: 'customer', baseUrl: '', store: { read: async () => null, write: async () => {} },
    fetch: (async (url: string, init: RequestInit) => {
      if (url.endsWith('/customer/auth/tokens')) {
        server.onRefresh();
        return reply({ access_token: 'new', refresh_token: 'r2' }, 200);
      }
      const body = JSON.parse(init.body as string);
      server.sent.push({ url, key: (init.headers as Record<string, string>)['Idempotency-Key'] ?? null, body });
      return server.onPost ? server.onPost(body) : ok(body);
    }) as typeof fetch });
  void api.setTokens({ access_token: 'old', refresh_token: 'r1' });
  let keys = 0;
  const sender = createArrivalSender(() => `key-${++keys}`);
  const clock = { now: NOW as number | null };
  const send = (minutes: number | null, over: { callId?: string; proposalId?: string; isCurrent?: () => boolean } = {}) => {
    const session = api.getSession();
    return sender.send({ request: api.inSession(session), session, callId: 'C1', proposalId: 'P1', minutes, now: () => clock.now, isCurrent: () => true, ...over });
  };
  return { server, api, send, clock, ok, reply };
}
const lost = () => Promise.reject(new Error('lost'));

test('질문과 답변에 키를 붙여 보내고 연타는 한 번만 보낸다', async () => {
  const { server, send } = setup();
  assert.deepEqual(await Promise.all([send(null), send(null)]), [true, true]);
  await send(3);
  assert.deepEqual(server.sent, [
    { url: '/api/v1/customer/calls/C1/arrival-updates', key: 'key-1', body: { type: 'ASK' } },
    { url: '/api/v1/customer/calls/C1/arrival-updates', key: 'key-2', body: { type: 'REPLY', expected_arrival_at: '2026-12-29T07:03:00.500Z' } },
  ]);
});

test('결과를 모르면 처음 키와 본문을 그대로 다시 보낸다', async () => {
  for (const minutes of [null, 3]) {
    const { server, send, clock, ok, reply } = setup();
    const failures = [lost, () => reply(null, 503), () => reply(null, 429), () => ok(server.sent[0].body, { arrival_update_id: '' }),
      () => ok(server.sent[0].body, { type: minutes === null ? 'REPLY' : 'ASK' }), () => ok(server.sent[0].body, { sent_at: 'x' }),
      () => ok(server.sent[0].body, { expected_arrival_at: '2026-12-29T09:00:00Z' }), () => reply(null)];
    for (const failure of failures) {
      server.onPost = failure;
      await assert.rejects(send(minutes));
      clock.now! += 1000;
    }
    server.onPost = null;
    assert.equal(await send(minutes), true);
    assert.equal(server.sent.length, failures.length + 1);
    for (const sent of server.sent) assert.deepEqual(sent, server.sent[0]);
  }
});

test('성공이나 확정 거절 뒤의 같은 명령은 새 키를 쓴다', async () => {
  const { server, send, reply } = setup();
  await send(null);
  await send(null);
  for (const code of ['NO_OTHER_PARTY', 'NO_ARRIVAL_QUESTION']) {
    server.onPost = () => reply(null, 409, code);
    await assert.rejects(send(3), { code });
  }
  server.onPost = null;
  await send(3);
  assert.equal(new Set(server.sent.map((s) => s.key)).size, 5);
});

test('예정 시각이 지난 답은 다시 보내지 않고 새로 확인받는다', async () => {
  const { server, send, clock } = setup();
  server.onPost = lost;
  await assert.rejects(send(3));
  clock.now! += 3 * 60000;
  await assert.rejects(send(3), { code: 'ARRIVAL_TIME_PASSED' });
  assert.equal(server.sent.length, 1);
  server.onPost = null;
  await send(3);
  assert.notEqual(server.sent[1].key, server.sent[0].key);
  assert.notEqual(server.sent[1].body.expected_arrival_at, server.sent[0].body.expected_arrival_at);
});

test('다른 분을 고르거나 호출·배정이 다르면 다른 명령이다', async () => {
  const { server, send } = setup();
  server.onPost = lost;
  for (const attempt of [() => send(3), () => send(5), () => send(3), () => send(null), () => send(null, { callId: 'C2' }), () => send(null, { proposalId: 'P2' })]) {
    await assert.rejects(attempt());
  }
  assert.equal(new Set(server.sent.map((s) => s.key)).size, 6);
});

test('화면이나 계정이 바뀐 뒤에 온 응답은 성공으로 알리지 않는다', async () => {
  const { server, api, send, ok } = setup();
  let isCurrent = true;
  server.onPost = (body) => { isCurrent = false; return ok(body); };
  assert.equal(await send(null, { isCurrent: () => isCurrent }), false);

  server.onPost = lost;
  await assert.rejects(send(null));
  server.onPost = async (body) => { await api.setTokens({ access_token: 'other', refresh_token: 'r' }); return ok(body); };
  await assert.rejects(send(null), { code: 'SESSION_CHANGED' });
  server.onPost = null;
  await send(null);
  assert.notEqual(server.sent.at(-1)!.key, server.sent.at(-2)!.key);
});

test('화면이 바뀌었으면 처음에도, 인증을 갱신한 뒤에도 보내지 않는다', async () => {
  const gone = setup();
  assert.equal(await gone.send(null, { isCurrent: () => false }), false);
  assert.equal(gone.server.sent.length, 0);

  const { server, send, reply } = setup();
  let isCurrent = true;
  server.onPost = () => reply(null, 401);
  server.onRefresh = () => { isCurrent = false; };
  await assert.rejects(send(null, { isCurrent: () => isCurrent }), { code: 'NOT_RESENT' });
  assert.equal(server.sent.length, 1);
});

test('인증을 갱신하는 사이 답의 예정 시각이 지나면 다시 보내지 않는다', async () => {
  const { server, send, reply, clock } = setup();
  server.onPost = () => reply(null, 401);
  server.onRefresh = () => { clock.now! += 3 * 60000; };
  await assert.rejects(send(3), { code: 'NOT_RESENT' });
  assert.equal(server.sent.length, 1);
});

test('시각을 확인하지 못하는 동안에는 결과를 모르는 답을 버리지 않는다', async () => {
  const { server, send, clock } = setup();
  server.onPost = lost;
  await assert.rejects(send(3));
  clock.now = null;
  await assert.rejects(send(3), { code: 'CLOCK_UNKNOWN' });
  assert.equal(server.sent.length, 1);
  clock.now = NOW + 15000;
  server.onPost = null;
  await send(3);
  assert.deepEqual(server.sent[1], server.sent[0]);
});

test('공백 ID나 날짜가 아닌 시각은 성공으로 보지 않고, 시차 표기는 받는다', async () => {
  for (const over of [{ arrival_update_id: '  ' }, { sent_at: '1' }, { sent_at: '2026-02-30T07:00:00Z' }, { sent_at: '2026-12-29T25:00:00Z' }]) {
    const { server, send, ok } = setup();
    server.onPost = (body) => ok(body, over);
    await assert.rejects(send(null), { code: 'INVALID_ARRIVAL' }, JSON.stringify(over));
  }
  const { server, send, ok } = setup();
  server.onPost = (body) => ok(body, { sent_at: '2026-12-29T16:00:00+09:00', expected_arrival_at: '2026-12-29T16:03:00+09:00' });
  assert.equal(await send(3), true);
});

test('배정을 더 볼 수 없는 거절만 배차를 다시 확인한다', async () => {
  const { server, send, reply } = setup();
  for (const [status, code, expected] of [
    [403, 'NOT_CALL_MEMBER', true], [404, 'CALL_NOT_FOUND', true], [409, 'ASSIGNMENT_NOT_READY', true], [409, 'CONTACT_NOT_ALLOWED', true],
    [409, 'NO_OTHER_PARTY', false], [409, 'NO_ARRIVAL_QUESTION', false],
  ] as const) {
    server.onPost = () => reply(null, status, code);
    const error = await send(null).catch((e) => e);
    assert.equal(needsRecheck(error), expected, code);
  }
});

test('제안을 알아볼 수 없으면 보내지 않고 배차를 다시 확인하게 한다', async () => {
  const { server, send } = setup();
  server.onPost = lost;
  await assert.rejects(send(3));
  for (const proposalId of [null, '', '  ', 17, undefined]) {
    for (const minutes of [null, 3]) {
      const error = await send(minutes, { proposalId: proposalId as never }).catch((e) => e);
      assert.equal(error.code, 'UNKNOWN_ASSIGNMENT', JSON.stringify([proposalId, minutes]));
      assert.equal(needsRecheck(error), true);
    }
  }
  assert.equal(server.sent.length, 1);
});
