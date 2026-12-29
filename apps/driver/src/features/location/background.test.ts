import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createBackground } from './background.ts';

function setup() {
  const log: string[] = [];
  const state = { fails: false };
  const background = createBackground<number>({
    start: async () => {
      if (state.fails) throw new Error('no');
      log.push('start');
    },
    stop: async () => void log.push('stop'),
  });
  return { background, log, state };
}
const settle = () => new Promise<void>((resolve) => setImmediate(resolve));

test('근무 동안 받은 위치만 넘기고, 끝나면 멈춘다', async () => {
  const { background, log } = setup();
  const got: number[] = [];
  const watch = await background.watch((one) => got.push(one));
  background.receive(1);
  watch.remove();
  background.receive(2);
  await settle();
  assert.deepEqual(got, [1]);
  assert.deepEqual([log[0], log.includes('stop')], ['start', true]);
});

test('근무가 바로 바뀌면 이전 근무에는 넘기지 않고, 새 근무의 수집은 끄지 않는다', async () => {
  const { background, log } = setup();
  const old: number[] = [];
  const next: number[] = [];
  const first = await background.watch((one) => old.push(one));
  first.remove();
  await background.watch((one) => next.push(one));
  first.remove();
  background.receive(1);
  await settle();
  assert.deepEqual([old, next], [[], [1]]);
  assert.equal(log.at(-1), 'start');
});

test('지난번에 남은 작업이 위치를 주면 넘길 곳이 없으므로 끈다', async () => {
  const { background, log } = setup();
  background.receive(1);
  await settle();
  assert.deepEqual(log, ['stop']);
});

test('시작하지 못하면 알리고, 다시 시작할 수 있다', async () => {
  const { background, log, state } = setup();
  const got: number[] = [];
  state.fails = true;
  await assert.rejects(background.watch((one) => got.push(one)));
  background.receive(1);
  await settle();
  assert.deepEqual([got, log], [[], ['stop']]);
  state.fails = false;
  await background.watch((one) => got.push(one));
  background.receive(2);
  assert.deepEqual(got, [2]);
});
