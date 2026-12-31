import assert from 'node:assert/strict';
import { test } from 'node:test';

import { heightOf, wideAt } from './sheet.ts';

const drag = { from: 300, least: 120, natural: 300 };

test('끈 만큼 높이가 바뀌고 손잡이와 버튼은 남는다', () => {
  assert.equal(heightOf(drag, -73), 373);
  assert.equal(heightOf(drag, 41), 259);
  assert.equal(heightOf(drag, 900), 120);
});

test('접힌 시트를 끌어 올리면 펼친 내용으로, 펼친 시트를 많이 줄이면 접은 내용으로 바뀐다', () => {
  assert.equal(wideAt(310, drag, true), true);
  assert.equal(wideAt(330, drag, true), false);
  assert.equal(wideAt(200, drag, false), false);
  assert.equal(wideAt(130, drag, false), true);
});
