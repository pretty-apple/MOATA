import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';

import { createClock } from './clock.ts';
import { keepFresh } from './deadline.ts';

function setup(t: TestContext, { every, deadline, isSynced = true }: { every: number | null; deadline: string | null; isSynced?: boolean }) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const got = { tick: 0, loads: 0, stop: () => {} };
  const clock = createClock(() => got.tick);
  if (isSynced) clock.sync('2026-12-24T13:04:00Z', 0);
  got.stop = keepFresh({ clock, every, deadline, load: () => void got.loads++ });
  const pass = (ms: number) => {
    for (let left = ms; left > 0; left -= Math.min(left, 100)) {
      got.tick += Math.min(left, 100);
      t.mock.timers.tick(Math.min(left, 100));
    }
  };
  return { got, pass };
}

test('마감이 되면 조회하고, 서버가 아직 닫지 않았으면 이어서 확인한다', (t) => {
  const { got, pass } = setup(t, { every: null, deadline: '2026-12-24T13:04:11Z' });
  pass(9900);
  assert.equal(got.loads, 0);
  pass(100);
  assert.equal(got.loads, 1);
  pass(1000);
  assert.equal(got.loads, 2);
  got.stop();
  pass(5000);
  assert.equal(got.loads, 2);
});

test('이미 지났거나 서버 시각을 모르면 곧 확인한다', (t) => {
  const { got, pass } = setup(t, { every: null, deadline: '2026-12-24T13:04:11Z', isSynced: false });
  pass(1000);
  assert.equal(got.loads, 1);
});

test('마감이 없어도 정한 간격으로 조회하고, 둘 다 없으면 조회하지 않는다', (t) => {
  const { got, pass } = setup(t, { every: 5000, deadline: null });
  pass(14_000);
  assert.equal(got.loads, 2);
  got.stop();
  t.mock.timers.reset();
  const idle = setup(t, { every: null, deadline: null });
  idle.pass(60_000);
  assert.equal(idle.got.loads, 0);
});

test('마감이 지난 뒤의 잦은 확인은 다섯 번까지만 하고 원래 간격으로 돌아간다', (t) => {
  const { got, pass } = setup(t, { every: 10_000, deadline: '2026-12-24T13:03:00Z' });
  pass(5000);
  assert.equal(got.loads, 5);
  pass(9900);
  assert.equal(got.loads, 5);
  pass(100);
  assert.equal(got.loads, 6);
});
