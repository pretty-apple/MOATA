import assert from 'node:assert/strict';
import { test } from 'node:test';

import { decodePolyline, walkMap } from './walk.ts';

const PICKUP = { pickup_zone_id: 'B', name: 'B구역', bay_id: 'B-3', bay_name: '3번 칸', lat: 37.5154, lng: 127.0731 };
const ENCODED = '_p~iF~ps|U_ulLnnqC_mqNvxq`@'; // 서버 테스트와 같은 인코딩 규격의 예시

test('서버가 보낸 경로 문자열을 좌표로 푼다', () => {
  assert.deepEqual(decodePolyline(ENCODED), [{ lat: 38.5, lng: -120.2 }, { lat: 40.7, lng: -120.95 }, { lat: 43.252, lng: -126.453 }]);
});

test('비었거나 깨진 경로는 일부만 그리지 않고 비운다', () => {
  for (const text of [null, undefined, '', ENCODED.slice(0, -1), `${ENCODED} `, '한글', '~~~~~~~~~~~~']) assert.deepEqual(decodePolyline(text), []);
});

test('경로가 없으면 승차 지점만 표시하고 직선을 그리지 않는다', () => {
  const pins = [{ lat: 37.5154, lng: 127.0731, name: 'B구역 3번 칸', order: 1, isMine: true }];
  assert.deepEqual(walkMap({ pickup: PICKUP, walk_polyline: null }), { line: [], pins });
  assert.deepEqual(walkMap({ pickup: PICKUP, walk_polyline: '_p~iF~ps|U' }), { line: [], pins });
  assert.equal(walkMap({ pickup: PICKUP, walk_polyline: ENCODED })?.line.length, 3);
});

test('승차 지점의 좌표가 없거나 범위를 벗어나면 지도를 만들지 않는다', () => {
  for (const wrong of [{ lat: null }, { lng: undefined }, { lat: NaN }, { lat: 90.1 }, { lng: -180.1 }, { lng: '127' }]) {
    const pickup = { ...PICKUP, ...wrong } as unknown as typeof PICKUP;
    assert.equal(walkMap({ pickup, walk_polyline: ENCODED }), null);
  }
});
