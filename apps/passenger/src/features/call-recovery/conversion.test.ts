import assert from 'node:assert/strict';
import { test } from 'node:test';

import { agree, idle, lost, rechecked, refresh, rejected, send, show, type Latest, type Quote } from './conversion.ts';

const NOW = Date.parse('2026-12-29T07:00:00Z');
const QUOTE: Quote = { id: 'Q1', callId: 'C1', version: 3, headcount: 2, expiresAt: '2026-12-29T07:01:00Z' };
const CALL: Latest = { call_id: 'C1', state_version: 3, headcount: 2, trip_id: null };
const agreed = () => agree(show(idle, QUOTE), CALL, NOW);

test('보여 준 견적에 직접 동의한 뒤에만 한 번 보낸다', () => {
  assert.equal(send(idle, CALL, NOW), null);
  assert.equal(send(show(idle, QUOTE), CALL, NOW), null);
  const sending = send(agreed(), CALL, NOW)!;
  assert.deepEqual(sending, { phase: 'SENDING', quote: QUOTE });
  assert.equal(send(sending, CALL, NOW), null);
  assert.equal(show(sending, { ...QUOTE, id: 'Q2' }), sending);
});

test('호출·버전·기한이 어긋나거나 배정되면 동의를 지운다', () => {
  for (const [call, now] of [
    [{ ...CALL, call_id: 'C2' }, NOW], [{ ...CALL, state_version: 4 }, NOW], [{ ...CALL, trip_id: 'T1' }, NOW],
    [null, NOW], [CALL, NOW + 60_000], [CALL, null],
  ] as const) {
    assert.deepEqual(refresh(agreed(), call, now), idle, JSON.stringify([call, now]));
    assert.equal(agree(show(idle, QUOTE), call, now).phase, 'IDLE');
    assert.equal(send(agreed(), call, now), null);
  }
  for (const quote of [{ ...QUOTE, id: ' ' }, { ...QUOTE, expiresAt: 'x' }]) assert.equal(agree(show(idle, quote), CALL, NOW).phase, 'IDLE');
  const kept = agreed();
  assert.equal(refresh(kept, CALL, NOW), kept);
  assert.equal(show(kept, { ...QUOTE, id: 'Q2' }).phase, 'SHOWN');
});

test('응답을 잃으면 다시 조회해 결과를 확인하기 전에는 새로 동의하거나 보내지 않는다', () => {
  const sent = send(agreed(), CALL, NOW)!;
  const unknown = lost(sent, sent);
  assert.equal(unknown.phase, 'RECHECK');
  assert.equal(refresh(unknown, { ...CALL, state_version: 9 }, NOW + 600_000), unknown);
  assert.equal(show(unknown, { ...QUOTE, id: 'Q2' }), unknown);
  assert.equal(agree(unknown, CALL, NOW), unknown);
  assert.equal(send(unknown, CALL, NOW), null);
  assert.equal(rechecked(unknown, unknown, null), unknown);
  assert.equal(rechecked(unknown, unknown, true).phase, 'DONE');
  assert.deepEqual(rechecked(unknown, unknown, false), idle);
});

test('거절은 동의를 지우고, 보내지 않은 상태에는 늦은 결과를 적용하지 않는다', () => {
  const sent = send(agreed(), CALL, NOW)!;
  assert.deepEqual(rejected(sent, sent), idle);
  const shown = show(idle, QUOTE);
  assert.equal(lost(shown, shown), shown);
  assert.equal(rejected(shown, shown), shown);
  assert.equal(rechecked(shown, shown, true), shown);
});

test('없는 날짜·빈 ID·불완전한 버전에는 동의할 수 없다', () => {
  for (const at of ['2027-02-30T07:00:00Z', '2027-01-01', '2027-01-01T07:00:00+24:00']) {
    assert.equal(agree(show(idle, { ...QUOTE, expiresAt: at }), CALL, NOW).phase, 'IDLE', at);
  }
  for (const id of ['  ', undefined, 17] as never[]) {
    assert.equal(agree(show(idle, { ...QUOTE, callId: id }), { ...CALL, call_id: id }, NOW).phase, 'IDLE');
    assert.equal(agree(show(idle, { ...QUOTE, id }), CALL, NOW).phase, 'IDLE');
  }
  assert.equal(agree(show(idle, { ...QUOTE, version: undefined as never }), { ...CALL, state_version: undefined as never }, NOW).phase, 'IDLE');
});

test('이전 시도의 늦은 결과는 새 시도를 바꾸지 않는다', () => {
  const first = send(agreed(), CALL, NOW)!;
  const unknown = lost(first, first);
  const second = send(agree(show(rechecked(unknown, unknown, false), QUOTE), CALL, NOW), CALL, NOW)!;
  assert.equal(lost(second, first), second);
  assert.equal(rejected(second, first), second);
  assert.equal(lost(second, second).phase, 'RECHECK');
});

test('겹쳐 보낸 재조회의 늦은 답은 다음 시도에 적용하지 않는다', () => {
  const lostSend = () => {
    const sent = send(agreed(), CALL, NOW)!;
    return lost(sent, sent);
  };
  const first = lostSend();
  assert.deepEqual(rechecked(first, first, false), idle);
  const second = lostSend();
  assert.equal(rechecked(second, first, false), second);
  assert.equal(rechecked(second, first, true), second);
});

test('보여 준 견적은 고정되고, 바뀐 견적은 새 동의가 필요하다', () => {
  const quote = { ...QUOTE };
  const state = agree(show(idle, quote), CALL, NOW);
  Object.assign(quote, { id: 'Q2', expiresAt: '2026-12-29T07:03:00Z' });
  assert.deepEqual(state.quote, QUOTE);
  assert.equal(send(state, CALL, NOW + 90_000), null);
});

test('인원이 바뀌거나 알 수 없으면 동의를 지운다', () => {
  assert.deepEqual(refresh(agreed(), { ...CALL, headcount: 1 }, NOW), idle);
  assert.equal(send(agreed(), { ...CALL, headcount: 1 }, NOW), null);
  for (const headcount of [undefined, 0, 1.5] as never[]) {
    assert.equal(agree(show(idle, { ...QUOTE, headcount }), { ...CALL, headcount }, NOW).phase, 'IDLE', String(headcount));
  }
});
