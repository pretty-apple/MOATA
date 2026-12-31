import assert from 'node:assert/strict';
import { test } from 'node:test';

import { distance, koreanTime, minuteRange, won } from './format.ts';

test('예상 요금이 null이면 0원이 아니라 확인 중으로 보인다', () => {
  assert.equal(won(null), '요금 확인 중');
  assert.equal(won(0), '0원');
  assert.equal(won(12000), '12,000원');
});

test('시간과 거리 표시', () => {
  assert.equal(minuteRange(480, 720), '8~12분');
  assert.equal(minuteRange(421, 480), '8분');
  assert.equal(distance(7800), '7.8km');
  assert.equal(distance(950), '950m');
  assert.equal(koreanTime('2026-12-27T15:05:00Z'), '00:05');
});
