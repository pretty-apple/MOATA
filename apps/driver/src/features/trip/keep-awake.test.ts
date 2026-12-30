import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';

import { createKeepAwake } from './keep-awake.ts';

const settle = () => new Promise((resolve) => setTimeout(resolve));

function setup(t: TestContext) {
  const errors = t.mock.method(console, 'error', () => {});
  const calls: { name: string; done: () => Promise<unknown>; fail: () => Promise<unknown> }[] = [];
  const world = { awake: false };
  const ask = (name: string, awake: boolean) => () => new Promise<void>((resolve, reject) => {
    calls.push({
      name,
      done: () => (world.awake = awake, resolve(), settle()),
      fail: () => (reject(new Error(name)), settle()),
    });
  });
  return { calls, world, errors, keepAwake: createKeepAwake(ask('on', true), ask('off', false)) };
}

test('켜기가 늦게 끝나고 그 전에 화면을 벗어나면 꺼진 채로 끝난다', async (t) => {
  const { calls, world, keepAwake } = setup(t);
  keepAwake(true);
  keepAwake(false);
  await settle();
  assert.deepEqual(calls.map((c) => c.name), ['on']);
  await calls[0].done();
  assert.deepEqual(calls.map((c) => c.name), ['on', 'off']);
  await calls[1].done();
  assert.equal(world.awake, false);
});

test('켜기, 끄기, 켜기를 빠르게 해도 켜진 채로 끝난다', async (t) => {
  const { calls, world, keepAwake } = setup(t);
  for (const on of [true, false, true]) keepAwake(on);
  await settle();
  for (const count of [1, 2, 3]) {
    assert.equal(calls.length, count);
    await calls[count - 1].done();
  }
  assert.deepEqual(calls.map((c) => c.name), ['on', 'off', 'on']);
  assert.equal(world.awake, true);
});

test('켜기나 끄기가 실패해도 다음 요청을 처리하고 오류를 남긴다', async (t) => {
  const unhandled = t.mock.fn();
  process.on('unhandledRejection', unhandled);
  t.after(() => process.off('unhandledRejection', unhandled));
  const { calls, world, errors, keepAwake } = setup(t);
  for (const on of [true, false, true]) keepAwake(on);
  await settle();
  await calls[0].fail();
  await calls[1].fail();
  await calls[2].done();
  assert.equal(world.awake, true);
  keepAwake(false);
  await settle();
  await calls[3].fail();
  assert.equal(errors.mock.callCount(), 3);
  assert.equal(unhandled.mock.callCount(), 0);
});
