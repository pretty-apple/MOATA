import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createClock } from './clock.ts';

const AT = Date.parse('2026-12-24T13:04:00Z');

test('서버 시각을 받은 뒤 흐른 시간만 더한다', () => {
  let tick = 1000;
  const clock = createClock(() => tick);
  assert.equal(clock.now(), null);
  clock.sync('2026-12-24T13:04:00Z', 1000);
  tick = 6000;
  assert.equal(clock.now(), AT + 1000 + 5000);
});

test('초 아래를 버린 서버 시각보다 늦지 않게 잡고, 더 정확한 값만 받아들인다', () => {
  let tick = 0;
  const clock = createClock(() => tick);
  clock.sync('2026-12-24T13:04:00Z', 0);
  tick = 900;
  clock.sync('2026-12-24T13:04:00Z', 900);
  assert.equal(clock.now(), AT + 1000);
  tick = 9000;
  clock.sync('2026-12-24T13:04:09Z', 1000);
  assert.equal(clock.now(), AT + 1000 + 8100);
});

test('앱이 쉬었다 돌아오면 새 시각을 받기 전까지 모른다', () => {
  const clock = createClock(() => 0);
  clock.sync('2026-12-24T13:04:00Z', 0);
  clock.reset();
  assert.equal(clock.now(), null);
  clock.sync('엉뚱한 값', 0);
  assert.equal(clock.now(), null);
});

test('위치에 쓰는 시각은 서버의 실제 시각보다 앞서지 않는다', () => {
  let tick = 0;
  const clock = createClock(() => tick);
  const serverAt = () => AT + 200 + tick; // 앱이 받는 값은 초 아래가 버려진 서버 시각이다
  for (const [sentAt, receivedAt] of [[0, 300], [5000, 5050], [9790, 9900]]) {
    tick = sentAt + 20;
    const answered = `${new Date(serverAt()).toISOString().slice(0, 19)}Z`;
    tick = receivedAt;
    clock.sync(answered, sentAt);
    assert.ok(clock.past()! <= serverAt());
    assert.ok(clock.now()! >= serverAt());
  }
  assert.ok(serverAt() - clock.past()! < 1000);
  clock.reset();
  assert.equal(clock.past(), null);
});
