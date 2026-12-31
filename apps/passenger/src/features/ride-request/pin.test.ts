import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createPin } from './pin.ts';

const START = { name: '잠실종합운동장', address: '서울 송파구 올림픽로 25', lat: 37.5153, lng: 127.073 };
const found = (lat: number, more = {}) => ({ name: `건물 ${lat}`, address: `주소 ${lat}`, lat, lng: 127, is_in_service_area: true, ...more });
const settle = () => new Promise((resolve) => setTimeout(resolve));

function setup(start: typeof START | null = START) {
  const asked: { lat: number; done: (items: ReturnType<typeof found>[]) => Promise<unknown>; lose: () => Promise<unknown> }[] = [];
  const pin = createPin(start, ({ lat }) => new Promise((resolve, reject) => {
    asked.push({ lat, done: (items) => (resolve(items), settle()), lose: () => (reject(new Error('끊김')), settle()) });
  }), () => '잠시 후 다시 시도해 주세요.');
  return { asked, pin };
}

test('핀을 옮기지 않으면 고른 장소를 그대로 쓴다', () => {
  const { asked, pin } = setup();
  assert.deepEqual(pin.get(), { place: START, isBusy: false, notice: '', error: '' });
  assert.equal(asked.length, 0);
});

test('아직 고른 곳이 없으면 핀을 옮기거나 검색한 곳을 고를 때까지 정할 수 없다', () => {
  const { asked, pin } = setup(null);
  assert.deepEqual(pin.get(), { place: null, isBusy: false, notice: '', error: '' });
  pin.retry();
  assert.equal(asked.length, 0);
  pin.choose(START);
  assert.deepEqual([pin.get().place, asked.length], [START, 0]);
});

test('주소를 찾는 중에 검색한 곳을 고르면 늦게 온 주소가 그곳을 바꾸지 않는다', async () => {
  const { asked, pin } = setup();
  pin.move({ lat: 37.6, lng: 127 });
  pin.choose(START);
  await asked[0].done([found(37.6)]);
  assert.deepEqual([pin.get().place, pin.get().isBusy], [START, false]);
});

test('핀을 옮기면 그 자리의 주소로 바뀌고, 찾는 동안에는 정할 수 없다', async () => {
  const { asked, pin } = setup();
  pin.move({ lat: 37.6, lng: 127 });
  assert.deepEqual([pin.get().place, pin.get().isBusy], [null, true]);
  await asked[0].done([found(37.6)]);
  assert.deepEqual(pin.get(), { place: { name: '건물 37.6', address: '주소 37.6', lat: 37.6, lng: 127 }, isBusy: false, notice: '', error: '' });
});

test('지도를 끌기 시작하면 멈춰서 새 주소를 찾을 때까지 앞의 장소로 정할 수 없다', async () => {
  const { asked, pin } = setup();
  pin.lift();
  assert.deepEqual([pin.get().place, pin.get().isBusy, asked.length], [null, true, 0]);
  pin.move({ lat: 37.6, lng: 127 });
  pin.lift();
  await asked[0].done([found(37.6)]);
  assert.deepEqual([pin.get().place, pin.get().isBusy], [null, true]);
  pin.move({ lat: 37.61, lng: 127 });
  await asked[1].done([found(37.61)]);
  assert.deepEqual([pin.get().place?.lat, pin.get().isBusy], [37.61, false]);
});

test('늦게 온 앞의 주소나 오류는 마지막 핀을 바꾸지 않는다', async () => {
  const { asked, pin } = setup();
  for (const lat of [37.5, 37.55, 37.6]) pin.move({ lat, lng: 127 });
  await asked[2].done([found(37.6)]);
  await asked[0].done([found(37.5)]);
  await asked[1].lose();
  assert.deepEqual([pin.get().place?.lat, pin.get().error, pin.get().isBusy], [37.6, '', false]);
});

test('주소가 없거나 부를 수 없는 지역이면 이유를 알리고 정하지 못하게 한다', async () => {
  const { asked, pin } = setup();
  pin.move({ lat: 0, lng: 0 });
  await asked[0].done([]);
  assert.deepEqual([pin.get().place, pin.get().notice], [null, '이 자리의 주소를 찾지 못했어요. 지도를 조금 움직여 주세요.']);
  pin.move({ lat: 35, lng: 127 });
  assert.equal(pin.get().notice, '');
  await asked[1].done([found(35, { is_in_service_area: false })]);
  assert.deepEqual([pin.get().place, pin.get().notice], [null, '아직 모아타를 부를 수 없는 지역이에요.']);
});

test('조회에 실패하면 같은 자리로 다시 찾을 수 있다', async () => {
  const { asked, pin } = setup();
  pin.move({ lat: 37.6, lng: 127 });
  await asked[0].lose();
  assert.deepEqual([pin.get().place, pin.get().error], [null, '잠시 후 다시 시도해 주세요.']);
  pin.retry();
  assert.deepEqual([asked[1].lat, pin.get().error], [37.6, '']);
  await asked[1].done([found(37.6)]);
  assert.equal(pin.get().place?.lat, 37.6);
});
