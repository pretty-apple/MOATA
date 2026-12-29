import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';

import { openSocket } from './socket.ts';

class Fake {
  static all: Fake[] = [];
  readyState = 1;
  sent: string[] = [];
  onopen = () => {};
  onmessage = (_: { data: string }) => {};
  onclose = (_: { code: number }) => {};
  constructor() {
    Fake.all.push(this);
  }
  send(text: string) {
    this.sent.push(text);
  }
  close() {
    this.readyState = 3;
  }
  drop(code: number) {
    this.readyState = 3;
    this.onclose({ code });
  }
}
const settle = () => new Promise<void>((resolve) => setImmediate(resolve));

async function setup(t: TestContext) {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  Fake.all = [];
  const got: string[] = [];
  const counts = { refresh: 0 };
  const socket = openSocket({
    refresh: async () => void counts.refresh++, getToken: () => `t${counts.refresh}`, create: () => new Fake() as never, onEvent: ({ type }) => void got.push(type),
  });
  await settle();
  const reconnect = async () => {
    t.mock.timers.tick(6000);
    await settle();
  };
  return { socket, got, counts, reconnect };
}

test('인증이 끝나기 전에는 보내지 않는다', async (t) => {
  const { socket, got } = await setup(t);
  const [ws] = Fake.all;
  ws.onopen();
  assert.deepEqual(JSON.parse(ws.sent[0]), { type: 'auth', data: { access_token: 't1' } });
  assert.equal(socket.send({ type: 'driver.location.report' }), false);
  ws.onmessage({ data: '{"type":"auth.ok","data":{}}' });
  assert.equal(socket.send({ type: 'driver.location.report' }), true);
  assert.equal(ws.sent.length, 2);
  assert.deepEqual(got, ['auth.ok']);
  socket.close();
});

test('끊기면 토큰을 확인하고 다시 붙는다. 다시 인증하기 전에는 보내지 않는다', async (t) => {
  const { socket, counts, reconnect } = await setup(t);
  for (const code of [1012, 4401]) {
    const ws = Fake.all.at(-1)!;
    ws.onopen();
    ws.onmessage({ data: '{"type":"auth.ok","data":{}}' });
    ws.drop(code);
    assert.equal(socket.send({}), false);
    await reconnect();
  }
  assert.equal(Fake.all.length, 3);
  assert.equal(counts.refresh, 3);
  assert.equal(socket.send({}), false);
  socket.close();
});

test('권한이 없거나 다른 연결로 바뀌면 다시 붙지 않는다', async (t) => {
  for (const code of [4403, 4409]) {
    const { socket, reconnect } = await setup(t);
    Fake.all[0].drop(code);
    await reconnect();
    assert.equal(Fake.all.length, 1);
    socket.close();
    t.mock.timers.reset();
  }
});

test('닫은 뒤에는 다시 붙지 않고, 읽을 수 없는 메시지는 버린다', async (t) => {
  const { socket, got, reconnect } = await setup(t);
  Fake.all[0].onmessage({ data: 'pong' });
  assert.deepEqual(got, []);
  socket.close();
  Fake.all[0].drop(1000);
  await reconnect();
  assert.equal(Fake.all.length, 1);
});

test('닫은 뒤에 도착한 메시지는 전하지 않는다', async (t) => {
  const { socket, got } = await setup(t);
  const [ws] = Fake.all;
  ws.onopen();
  socket.close();
  ws.onmessage({ data: '{"type":"dispatch.assigned","data":{}}' });
  assert.deepEqual(got, []);
});

test('다시 연결하라고 하면 바로 새로 인증하고, 옛 연결은 새 연결을 건드리지 않는다', async (t) => {
  const { socket, got } = await setup(t);
  const [old] = Fake.all;
  old.onopen();
  old.onmessage({ data: '{"type":"auth.ok"}' });
  socket.restart();
  socket.restart();
  assert.equal(socket.send({}), false);
  await settle();
  assert.equal(Fake.all.length, 2);
  assert.equal(old.readyState, 3);
  const renewed = Fake.all[1];
  renewed.onopen();
  renewed.onmessage({ data: '{"type":"auth.ok"}' });
  const { length } = old.sent;
  old.onopen();
  t.mock.timers.tick(30_000);
  assert.deepEqual([old.sent.length, renewed.sent.at(-1)], [length, 'ping']);
  old.onmessage({ data: '{"type":"late"}' });
  old.drop(1005);
  assert.equal(socket.send({}), true);
  t.mock.timers.tick(6000);
  await settle();
  assert.equal(Fake.all.length, 2);
  assert.deepEqual(got, ['auth.ok', 'auth.ok']);
  socket.close();
  socket.restart();
  await settle();
  assert.equal(Fake.all.length, 2);
});

test('종류를 알 수 없는 메시지는 버린다', async (t) => {
  const { socket, got } = await setup(t);
  for (const data of ['null', '1', '{}', '{"type":3}']) Fake.all[0].onmessage({ data });
  assert.deepEqual(got, []);
  socket.close();
});

test('타이머가 멈춘 백그라운드에서도, 기다릴 만큼 지났으면 보내려 할 때 한 번만 다시 붙는다', async (t) => {
  let now = 1_000_000;
  t.mock.method(Date, 'now', () => now);
  const { socket, counts } = await setup(t);
  Fake.all[0].drop(4401);
  assert.equal(socket.send({}), false);
  await settle();
  assert.equal(Fake.all.length, 1);
  now += 6000;
  socket.send({});
  socket.send({});
  await settle();
  assert.equal(Fake.all.length, 2);
  assert.equal(counts.refresh, 2);
  t.mock.timers.tick(6000);
  await settle();
  assert.equal(Fake.all.length, 2);
  socket.close();
  now += 6000;
  socket.send({});
  await settle();
  assert.equal(Fake.all.length, 2);
});
