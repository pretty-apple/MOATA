import assert from 'node:assert/strict';
import { test } from 'node:test';

import { placeOf } from './place.ts';

const fix = (accuracy: number | null, timestamp: number) => ({ coords: { latitude: 37.5, longitude: 127.1, accuracy }, timestamp });

test('방금 잰 정확한 위치만 보낸다', () => {
  const now = 100_000;
  assert.deepEqual(placeOf(fix(20, now - 10_000), now), { lat: 37.5, lng: 127.1 });
  assert.deepEqual(placeOf(fix(100, now), now), { lat: 37.5, lng: 127.1 });
  assert.equal(placeOf(fix(20, now - 10_001), now), null);
  assert.equal(placeOf(fix(101, now), now), null);
  assert.equal(placeOf(fix(null, now), now), null);
  assert.equal(placeOf(null, now), null);
});
