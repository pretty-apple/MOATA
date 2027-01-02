import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { Api } from '@moata/shared/src/api.ts';
import { createMock } from './mock.ts';
import type { Recommendation } from './recommendation.ts';

const PATH = '/driver/zone-recommendations';
const zones = [{ pickup_zone_id: 'z1', name: 'A', lat: 37.5, lng: 127, is_closed: false }, { pickup_zone_id: 'z2', name: 'B', lat: 37.5, lng: 127, is_closed: true }];

function setup() {
  let time = 1_000_000;
  const asked: string[] = [];
  const request = createMock((async (_: string, path: string) => (asked.push(path), { items: zones })) as Api['request'], () => time);
  const read = () => request<Recommendation | null>('GET', `${PATH}/current`);
  const reply = (id: string, decision: string) => request('POST', `${PATH}/${id}/responses`, { body: { decision } });
  return { read, reply, asked, request, pass: (ms: number) => void (time += ms) };
}

test('잠시 뒤 열린 승차장을 추천하고, 수락하면 남는다', async () => {
  const { read, reply, asked, pass } = setup();
  assert.equal(await read(), null);
  pass(8000);
  const one = await read();
  assert.deepEqual([one?.pickup_zone.pickup_zone_id, one?.status, one?.is_replay], ['z1', 'OFFERED', true]);
  await reply(one!.recommendation_id, 'ACCEPT');
  pass(600_000);
  assert.equal((await read())?.status, 'ACCEPTED');
  assert.deepEqual(asked, ['/driver/pickup-zones']);
});

test('거절하거나 지나간 추천은 다시 오지 않고, 다음에는 새 번호로 온다', async () => {
  const { read, reply, pass } = setup();
  await read();
  pass(8000);
  const one = await read();
  await reply(one!.recommendation_id, 'DECLINE');
  assert.equal(await read(), null);
  await assert.rejects(reply(one!.recommendation_id, 'ACCEPT'));
  pass(120_000);
  const two = await read();
  assert.notEqual(two?.recommendation_id, one?.recommendation_id);
  pass(60_000);
  assert.equal(await read(), null);
});

test('다른 요청은 서버로 보낸다', async () => {
  const { request, asked } = setup();
  await request('GET', '/driver/pickup-zones');
  assert.deepEqual(asked, ['/driver/pickup-zones']);
});
