import assert from 'node:assert/strict';
import { test } from 'node:test';

import { heightOf } from './sheet.ts';

test('끈 만큼 높이가 바뀌고 손잡이와 버튼은 남는다', () => {
  const drag = { from: 300, least: 120 };
  assert.equal(heightOf(drag, -73), 373);
  assert.equal(heightOf(drag, 41), 259);
  assert.equal(heightOf(drag, 900), 120);
});
