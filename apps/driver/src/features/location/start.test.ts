import assert from 'node:assert/strict';
import { test } from 'node:test';

import { startPlace } from './start.ts';

const NOW = 1_800_000_000_000;
const COORDS = { latitude: 37.5154, longitude: 127.0731, accuracy: 8, heading: null, speed: null } as { latitude: number; longitude: number; accuracy: number | null; heading: null; speed: null };
const at = (coords = {}, timestamp = NOW) => ({ coords: { ...COORDS, ...coords }, timestamp });
const phone = (links = {}) => ({ problem: async () => '', locate: async () => at(), now: () => NOW, waitMs: 20, ...links });

test('영업을 시작할 위치는 위도·경도·정확도만 담는다', async () => {
  assert.deepEqual((await startPlace(phone())).place, { lat: 37.5154, lng: 127.0731, accuracy_meters: 8 });
  assert.deepEqual((await startPlace(phone({ locate: async () => at({ latitude: 0, longitude: 0, accuracy: 0 }) }))).place, { lat: 0, lng: 0, accuracy_meters: 0 });
});

test('권한이나 위치 기능이 막혀 있으면 재지 않고 푸는 방법을 알린다', async () => {
  let count = 0;
  const locate = async () => (count++, at());
  await assert.rejects(startPlace(phone({ locate, problem: async () => '휴대폰 설정에서 정확한 위치를 허용해 주세요.' })), { code: 'NO_LOCATION', message: '휴대폰 설정에서 정확한 위치를 허용해 주세요.' });
  assert.equal(count, 0);
});

test('위치를 재지 못했거나 정확도가 없거나 값이 이상하거나 오래됐으면 이유를 알린다', async () => {
  const wrong = [at({ accuracy: null }), at({ accuracy: undefined }), at({ accuracy: -1 }), at({ accuracy: NaN }), at({ accuracy: Infinity }), at({ latitude: 91 }), at({ latitude: NaN }), at({ longitude: -181 }), at({}, NOW - 10_001),
    at({ latitude: null }), at({ longitude: null }), at({ latitude: undefined }), at({ latitude: '37.5' }), at({ accuracy: '8' }), at({}, NaN), at({}, null as never), { coords: COORDS } as never];
  for (const found of wrong) await assert.rejects(startPlace(phone({ locate: async () => found })), { code: 'NO_LOCATION', message: /찾지 못했어요/ });
  await assert.rejects(startPlace(phone({ locate: async () => { throw new Error('GPS'); } })), { code: 'NO_LOCATION', message: /찾지 못했어요/ });
  await assert.rejects(startPlace(phone({ problem: async () => { throw new Error('GPS'); } })), { code: 'NO_LOCATION', message: /찾지 못했어요/ });
});

test('보내기 직전까지 잰 지 10초가 지났는지 알 수 있다', async () => {
  let now = NOW;
  const { isFresh } = await startPlace(phone({ locate: async () => at({}, NOW - 4000), now: () => now }));
  assert.equal(isFresh(), true);
  now = NOW + 6000;
  assert.equal(isFresh(), true);
  now = NOW + 6001;
  assert.equal(isFresh(), false);
  now = NOW - 60_000; // 휴대폰 시계를 되돌리면 얼마나 지났는지 알 수 없다
  assert.equal(isFresh(), false);
});

test('GPS 시각이 휴대폰보다 앞서도 잰 때부터 10초를 센다', async () => {
  let now = NOW;
  const { isFresh } = await startPlace(phone({ locate: async () => at({}, NOW + 30_000), now: () => now }));
  assert.equal(isFresh(), true);
  now = NOW + 10_001;
  assert.equal(isFresh(), false);
});

test('위치가 끝내 오지 않으면 기다림을 멈추고 알린다', async () => {
  await assert.rejects(startPlace(phone({ locate: () => new Promise(() => {}) })), { code: 'NO_LOCATION', message: /찾지 못했어요/ });
});
