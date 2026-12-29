import assert from 'node:assert/strict';
import { test } from 'node:test';

import { choose, exitsOf, keep, pickedOf, signOf, toggle, type Choice } from './early.ts';
import { riding, type Rider } from './fixture.ts';
import type { Trip } from './rules.ts';

const rows = (now: Trip) => exitsOf(now).map(({ stop, isPast, meter, parties }) => [stop.sequence, isPast, meter, parties.map((p) => [p.order, p.members.map((m) => m.participant_id).join('')])]);
const paid = (...riders: Rider[]) => ({ ...riding(...riders), meter_total_krw: 9000 });
const none: Choice = { sequence: null, ids: [] };

test('첫 정차의 승객이 모두 내리고 다음 정차에 내릴 사람만 남아도 방금 정차한 곳에서 내릴 수 있다', () => {
  assert.deepEqual(rows(paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c2', 'BOARDED', 3])), [[2, true, 9000, [[2, 'b']]]]);
});

test('고른 곳에 따라 고를 승객과 미터 금액이 다르다', () => {
  const now = paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3], ['c', 'c2', 'BOARDED', 4]);
  assert.deepEqual(rows(now), [[2, true, 9000, [[1, 'b'], [2, 'c']]], [3, false, null, [[2, 'c']]]]);
});

test('아직 정차하지 않았으면 지금 하차지에서만 내리고 미터 금액을 묻는다', () => {
  assert.deepEqual(rows(riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 3], ['c', 'c2', 'BOARDED', 3])), [[2, false, null, [[1, 'b'], [2, 'c']]]]);
});

test('지금 하차지에서 한 명이라도 내렸으면 그곳만 후보이고 앞 금액을 쓴다', () => {
  const now = paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'ALIGHTED', 3], ['c', 'c2', 'BOARDED', 3], ['d', 'c2', 'BOARDED', 4]);
  assert.deepEqual(rows(now), [[3, false, 9000, [[2, 'd']]]]);
});

test('먼저 내린 승객만 있어도 그곳은 정차한 곳이다', () => {
  const now = paid(['a', 'c1', 'BOARDED', 2], ['b', 'c2', 'ALIGHTED', 2], ['c', 'c2', 'BOARDED', 3]);
  assert.deepEqual(rows(now), [[2, false, 9000, [[2, 'c']]]]);
});

test('여러 곳에 정차했으면 마지막으로 정차한 곳만 후보다', () => {
  const now = paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'ALIGHTED', 3], ['c', 'c2', 'BOARDED', 4]);
  assert.deepEqual(rows(now).map(([sequence]) => sequence), [3]);
});

test('아무도 내리지 않았고 모두 지금 하차지에서 내리면 고를 곳이 없다', () => {
  assert.deepEqual(exitsOf(riding(['a', 'c1', 'BOARDED', 2], ['b', 'c2', 'BOARDED', 2])), []);
});

test('운행 중이 아니면 고를 곳이 없다', () => {
  assert.deepEqual(exitsOf({ ...riding(['a', 'c1', 'BOARDED', 2], ['b', 'c2', 'BOARDED', 3]), status: 'ASSIGNED' }), []);
});

test('후보가 둘이면 묻고 하나면 그곳으로 정한다', () => {
  assert.deepEqual(keep(paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3], ['c', 'c2', 'BOARDED', 4]), none), none);
  assert.deepEqual(keep(riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 3]), none), { sequence: 2, ids: [] });
});

test('한 일행에서 여러 명을 고르고 다른 일행을 고르면 앞 선택을 지운다', () => {
  const now = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 3], ['c', 'c2', 'BOARDED', 3], ['d', 'c2', 'BOARDED', 4]);
  const first = toggle(now, { sequence: 2, ids: [] }, 'c');
  const both = toggle(now, first, 'd');
  assert.deepEqual(both.ids, ['c', 'd']);
  assert.deepEqual(toggle(now, both, 'c').ids, ['d']);
  assert.deepEqual(toggle(now, both, 'b').ids, ['b']);
});

test('곳을 바꾸면 고른 승객을 지운다', () => {
  assert.deepEqual(choose({ sequence: 2, ids: ['c'] }, 3), { sequence: 3, ids: [] });
  assert.deepEqual(choose({ sequence: 2, ids: ['c'] }, 2), { sequence: 2, ids: ['c'] });
});

test('보낼 내용은 고른 곳, 한 일행, 고른 승객, 미터 금액이다', () => {
  const now = paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3], ['c', 'c2', 'BOARDED', 4], ['d', 'c2', 'BOARDED', 4]);
  const picked = pickedOf(now, { sequence: 2, ids: ['d'] });
  assert.deepEqual([picked?.exit.stop.sequence, picked?.exit.meter, picked?.party.callId, picked?.party.members.map((m) => m.participant_id)], [2, 9000, 'c2', ['d']]);
  assert.equal(pickedOf(now, { sequence: 2, ids: [] }), null);
  assert.equal(pickedOf(now, none), null);
});

test('고르는 동안 승객이 내리면 그 승객만 지운다', () => {
  const now = paid(['a', 'c1', 'BOARDED', 2], ['c', 'c2', 'ALIGHTED', 2], ['d', 'c2', 'BOARDED', 3]);
  assert.deepEqual(keep(now, { sequence: 2, ids: ['c', 'd'] }), { sequence: 2, ids: ['d'] });
});

test('고른 곳이 후보에서 빠지면 곳과 승객을 모두 지운다', () => {
  const now = paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'ALIGHTED', 3], ['c', 'c2', 'BOARDED', 4], ['d', 'c2', 'BOARDED', 5]);
  assert.deepEqual(keep(now, { sequence: 2, ids: ['d'] }), none);
  const one = paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'ALIGHTED', 3], ['c', 'c2', 'BOARDED', 4]);
  assert.deepEqual(keep(one, { sequence: 2, ids: ['c'] }), { sequence: 3, ids: [] });
});

test('선택이 그대로여도 곳의 상태가 바뀌면 다시 확인받는다', () => {
  const choice = { sequence: 2, ids: ['c'] };
  const before = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 2], ['c', 'c2', 'BOARDED', 3]);
  const oneOff = paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 2], ['c', 'c2', 'BOARDED', 3]);
  const allOff = paid(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'ALIGHTED', 2], ['c', 'c2', 'BOARDED', 3]);
  assert.deepEqual([keep(oneOff, choice), keep(allOff, choice)], [choice, choice]);
  assert.equal(new Set([before, oneOff, allOff].map((now) => signOf(now, choice))).size, 3);
  assert.equal(signOf({ ...before, state_version: 99 }, choice), signOf(before, choice));
});
