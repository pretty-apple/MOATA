import assert from 'node:assert/strict';
import { test } from 'node:test';

import { arrowStretch, FOLLOW } from './map-props.ts';

test('기울인 지도에서 세모는 어느 쪽을 보든 화면에서 원래 비율로 보인다', () => {
  const flat = Math.cos((FOLLOW.tilt * Math.PI) / 180);
  const near = (actual: number, expected: number) => assert.ok(Math.abs(actual - expected) < 1e-9, `${actual} ${expected}`);
  near(arrowStretch(0, 0), 1 / flat);
  near(arrowStretch(180, 0), 1 / flat);
  near(arrowStretch(90, 0), flat);
  near(arrowStretch(0, 270), flat);
  near(arrowStretch(45, 0), 1);
  near(arrowStretch(350, 20), arrowStretch(20, 350));
});
