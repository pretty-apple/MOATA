import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError, type Api } from '@moata/shared/src/api.ts';
import { areaOf, createRecommendation, type Recommendation } from './recommendation.ts';

const NOW = Date.parse('2026-12-31T10:00:00Z');
const offer = (patch: Partial<Recommendation> = {}): Recommendation => ({
  recommendation_id: 'r1', status: 'OFFERED', expires_at: new Date(NOW + 120_000).toISOString(),
  pickup_zone: { pickup_zone_id: 'z1', name: 'B구역', lat: 37.5, lng: 127 }, reasons: [], expected_people: 10, distance_meters: 500, drive_seconds: 120, is_replay: false, ...patch,
});

function setup(reads: (Recommendation | null | ApiError)[], answer: () => unknown = () => ({})) {
  const sent: { path: string; body: unknown; key?: string }[] = [];
  let keys = 0;
  let isWaiting = true;
  const request = (async (method: string, path: string, options?: { body?: unknown; idempotencyKey?: string }) => {
    if (method === 'POST') {
      sent.push({ path, body: options?.body, key: options?.idempotencyKey });
      return answer();
    }
    const next = reads.length > 1 ? reads.shift() : reads[0];
    if (next instanceof ApiError) throw next;
    return next;
  }) as Api['request'];
  const store = createRecommendation({ request, now: () => NOW, newKey: () => `k${++keys}`, canAsk: () => isWaiting });
  store.open();
  return { store, sent, setWaiting: (on: boolean) => void (isWaiting = on) };
}

test('응답 시간은 30초이고, 서버 마감이 더 이르면 그때까지다', async () => {
  const long = setup([offer()]);
  await long.store.load();
  assert.equal(Date.parse(long.store.get().until!) - NOW, 30_000);
  const short = setup([offer({ expires_at: new Date(NOW + 9000).toISOString() })]);
  await short.store.load();
  assert.equal(Date.parse(short.store.get().until!) - NOW, 9000);
});

test('수락하면 수락한 추천이 남는다', async () => {
  const { store, sent } = setup([offer(), offer({ status: 'ACCEPTED' })]);
  await store.load();
  assert.equal(await store.reply('ACCEPT'), true);
  assert.deepEqual(sent, [{ path: '/driver/zone-recommendations/r1/responses', body: { decision: 'ACCEPT' }, key: 'k1' }]);
  assert.equal(store.get().until, null);
});

test('거절한 추천은 늦은 조회에 남아 있어도 다시 띄우지 않는다', async () => {
  const { store, sent } = setup([offer()], () => { throw new ApiError(0, 'NETWORK', '연결 끊김'); });
  await store.load();
  assert.equal(await store.reply('DECLINE'), false);
  assert.equal(store.get().current, null);
  assert.equal(sent.length, 1);
  await store.reply('DECLINE');
  assert.equal(sent.length, 1);
});

test('이미 끝난 추천을 수락하면 이유를 알리고 치운다', async () => {
  const { store } = setup([offer()], () => { throw new ApiError(409, 'RECOMMENDATION_EXPIRED', '시간이 지났습니다.'); });
  await store.load();
  assert.equal(await store.reply('ACCEPT'), false);
  assert.equal(store.get().current, null);
});

test('수락 응답을 잃었어도 서버에 저장됐으면 수락으로 본다', async () => {
  const { store } = setup([offer(), offer({ status: 'ACCEPTED' })], () => { throw new ApiError(0, 'NETWORK', '연결 끊김'); });
  await store.load();
  assert.equal(await store.reply('ACCEPT'), true);
});

test('서버에 추천 기능이 없으면 추천이 없는 것으로 보고 오류를 띄우지 않는다', async () => {
  const { store } = setup([new ApiError(404, 'NOT_FOUND', '없음')]);
  await store.load();
  assert.deepEqual([store.get().current, store.get().isMissing, store.get().error], [null, true, '']);
});

test('배차 대기가 아니거나 추천이 닫히면 치운다', async () => {
  const { store, setWaiting } = setup([offer({ status: 'ACCEPTED' })]);
  await store.load();
  assert.equal(store.get().current?.status, 'ACCEPTED');
  setWaiting(false);
  await store.load();
  assert.equal(store.get().current, null);
  const closed = setup([offer({ status: 'CLOSED' })]);
  await closed.store.load();
  assert.equal(closed.store.get().current, null);
});

test('배차 전 추천은 구역으로 부르고 두 번 붙이지 않는다', () => {
  assert.equal(areaOf('동문 앞'), '동문 앞 구역');
  assert.equal(areaOf('동문 앞 구역'), '동문 앞 구역');
});
