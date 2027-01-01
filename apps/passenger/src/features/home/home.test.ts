import assert from 'node:assert/strict';
import { test } from 'node:test';

import { agoText, couponText, districtOf, inTime, latestTrip } from './home.ts';

test('현재 위치는 시·군·구까지만 짧게 보여 준다', () => {
  assert.deepEqual(
    ['경기 용인시 수지구 포은대로 435', '서울특별시 송파구 올림픽로 25', '부산광역시 중구 1', '서울 송파구 올림픽로 25', '강원특별자치도 양양군 양양읍 1', '세종특별자치시 한누리대로 2130', '', null].map(districtOf),
    ['용인시 수지구', '서울 송파구', '부산 중구', '서울 송파구', '강원특별자치도 양양군', '세종특별자치시', null, null],
  );
});

test('며칠 전인지는 한국 날짜로 센다', () => {
  const now = Date.parse('2026-12-31T00:30:00+09:00');
  assert.deepEqual(
    ['2026-12-31T00:10:00+09:00', '2026-12-30T23:50:00+09:00', '2026-12-29T09:00:00+09:00', '2026-11-05T09:00:00+09:00'].map((at) => agoText(at, now)),
    ['오늘', '어제', '2일 전', '2026. 11. 5.'],
  );
});

test('최근 이용은 미결제가 위에 있어도 가장 나중에 탄 운행이다', () => {
  const trip = (trip_id: string | null, started_at: string | null, call_status = 'COMPLETED') => ({ trip_id, started_at, call_status }) as never;
  const items = [trip('old', '2026-12-01T00:00:00Z'), trip(null, null, 'UNMATCHED'), trip('new', '2026-12-30T00:00:00Z'), trip('canceled', '2026-12-31T00:00:00Z', 'CANCELED'), trip('missed', '2026-12-31T00:00:00Z', 'NO_SHOW')];
  assert.equal(latestTrip(items)?.trip_id, 'new');
  assert.equal(latestTrip([]), null);
});

test('쿠폰 안내는 실제로 가진 쿠폰대로 바뀐다', () => {
  const wallet = (...status: string[]) => ({ point_balance: 1200, coupons: status.map((one) => ({ status: one })) }) as never;
  assert.equal(couponText(null).title, '쿠폰·포인트 보기');
  assert.equal(couponText(wallet()).title, '첫 같이 타기 쿠폰 받기');
  assert.equal(couponText(wallet('AVAILABLE', 'USED')).note, '쓸 수 있는 쿠폰이 1장 있어요');
  assert.equal(couponText(wallet('USED')).note, '내 포인트 1,200P');
});

test('위치가 제때 안 잡히면 기다리기를 멈춘다', async () => {
  assert.equal(await inTime(Promise.resolve('위치'), 50), '위치');
  await assert.rejects(inTime(new Promise(() => {}), 5));
  await assert.rejects(inTime(Promise.reject(new Error('꺼짐')), 50), /꺼짐/);
});
