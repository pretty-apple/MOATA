import assert from 'node:assert/strict';
import { test } from 'node:test';

import { stopRows } from './stop-rows.ts';

test('타는 곳 다음에 하차 순서대로 한국 시각을 붙인다', () => {
  const rows = stopRows({
    pickup_at: '2026-12-30T13:15:00Z', entrance: '동문',
    stops: [{ sequence: 2, arrival_seconds: 1560, is_mine: true }, { sequence: 1, arrival_seconds: 1080, is_mine: false }],
  });
  assert.deepEqual(rows.map(({ time, title, isMine }) => [time, title, !!isMine]), [
    ['22:15', '동문', false], ['22:33', '다른 일행 하차', false], ['22:41', '우리 일행 하차', true],
  ]);
});

test('타는 곳이 아직 없으면 확인 중이라고 알린다', () => {
  assert.equal(stopRows({ pickup_at: '2026-12-30T13:15:00Z', entrance: null, stops: [] })[0].title, '타는 곳 확인 중');
});
