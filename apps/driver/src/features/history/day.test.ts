import assert from 'node:assert/strict';
import { test } from 'node:test';

import { dayTitle, koreaToday, minutesOf, moveDay } from './day.ts';

test('한국 날짜로 오늘을 고른다', () => {
  assert.equal(koreaToday(new Date('2026-12-28T14:59:59Z')), '2026-12-28');
  assert.equal(koreaToday(new Date('2026-12-28T15:00:00Z')), '2026-12-29');
});

test('달과 해를 넘겨 하루씩 움직인다', () => {
  assert.equal(moveDay('2026-12-31', 1), '2027-01-01');
  assert.equal(moveDay('2028-03-01', -1), '2028-02-29');
});

test('요일을 보여 준다', () => assert.equal(dayTitle('2026-12-28'), '12월 28일 (월)'));

test('출발과 종료 사이를 분으로 센다', () => {
  assert.equal(minutesOf('2026-12-22T13:14:00Z', '2026-12-22T13:33:20Z'), 19);
  assert.equal(minutesOf('2026-12-22T13:14:00Z', null), null);
  assert.equal(minutesOf(null, '2026-12-22T13:33:00Z'), null);
});
