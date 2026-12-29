import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import type { Alternative, Changes } from './actions.ts';
import { createChanges, isPending, respond, watchOf } from './changes.ts';

const ITEM: Alternative = {
  proposal_id: 'prop 1', version: 1, pickup: { name: 'A구역', bay_name: '2번 칸' }, pickup_at: '2026-12-29T13:21:00Z', walk_seconds: 120, wait_seconds: 600,
  party_fare_estimate_krw: 9800, party_fare_cap_krw: 12000, is_consent_required: true, is_representative: true, consent_reasons: ['FARE_INCREASED'],
  decision: null, before: { pickup_at: '2026-12-29T13:15:00Z', walk_seconds: 240, estimate_krw: 9000 }, arrival_at: '2026-12-29T13:50:00Z', is_all_answered: false, respond_by: '2026-12-29T13:10:45Z', expires_at: '2026-12-29T13:10:45Z',
};
const DATA: Changes = { call_id: 'C 1', is_changed: false, current: { name: 'B구역', is_closed: true }, current_offer: null, alternatives: [ITEM], other_zones: [] };
const NOW = Date.parse('2026-12-29T13:10:00Z');

function setup(answer: Changes | ApiError = DATA) {
  const server = { answer, calls: [] as unknown[][] };
  const request = (async (...args: unknown[]) => {
    server.calls.push(args);
    if (server.answer instanceof Error) throw server.answer;
    return server.answer;
  }) as never;
  const changes = createChanges({ request, callId: 'C 1' });
  changes.open();
  return { server, request, changes };
}

const event = (type: string, scope_id = 'C 1') => ({ type, data: {}, event_id: type + scope_id, occurred_at: '2026-12-29T13:10:00Z', scope: 'CALL', scope_id, state_version: 3 });

test('변경안을 읽어 보여 주고, 읽기만 한다', async () => {
  const { server, changes } = setup();
  await changes.load();
  assert.deepEqual(changes.get().data, DATA);
  assert.deepEqual(server.calls, [['GET', '/customer/calls/C%201/pickup-alternatives']]);
});

test('동의한 상한이 없는 호출의 변경안도 보여 준다', async () => {
  const { changes } = setup({ ...DATA, alternatives: [{ ...ITEM, party_fare_cap_krw: null }] });
  await changes.load();
  assert.equal(changes.get().data?.alternatives.length, 1);
});

test('다른 호출이나 빠진 값이 있는 응답은 쓰지 않는다', async () => {
  for (const bad of [{ ...DATA, call_id: 'C 2' }, { ...DATA, alternatives: [{ ...ITEM, walk_seconds: null as never }] }]) {
    const { changes } = setup(bad);
    await changes.load();
    assert.equal(changes.get().data, null);
    assert.ok(changes.get().error);
  }
});

test('승차를 시작했거나 끝난 호출이면 조용히 비운다', async () => {
  const { server, changes } = setup();
  await changes.load();
  server.answer = new ApiError(409, 'PICKUP_CHANGE_NOT_AVAILABLE', '지금은 승차 칸을 확인할 수 없습니다.');
  await changes.load();
  assert.deepEqual([changes.get().data, changes.get().error], [null, '']);
});

test('내 호출의 승차장 알림과 재접속에만 다시 읽는다', async () => {
  const { server, changes } = setup();
  for (const [type, id] of [['pickup.change_proposed', 'C 1'], ['pickup.changed', 'C 1'], ['pickup.change_proposed', 'C 2'], ['message.received', 'C 1']]) changes.onEvent(event(type, id));
  changes.onEvent({ type: 'auth.ok', data: {} });
  await changes.settled();
  assert.equal(server.calls.length, 3);
});

test('막혔거나 변경안이 있을 때만 자주 확인하고, 마감에 다시 읽는다', () => {
  assert.deepEqual(watchOf(DATA, false), { every: 10_000, deadline: ITEM.expires_at });
  assert.deepEqual(watchOf({ ...DATA, alternatives: [] }, true), { every: 10_000, deadline: null });
  assert.deepEqual(watchOf({ ...DATA, alternatives: [] }, false), { every: null, deadline: null });
  assert.deepEqual([isPending(DATA), isPending(null)], [true, false]);
});

test('대표만, 동의가 필요하고 아직 답하지 않은 변경안에, 기한 안에서만 답한다', async () => {
  const { server, request } = setup();
  const send = (item: Alternative, now: number | null = NOW) => respond({ request, now: () => now }, item, 'ACCEPTED', 'key-1');
  for (const item of [{ ...ITEM, is_representative: false }, { ...ITEM, is_consent_required: false }, { ...ITEM, decision: 'ACCEPTED' as const }])
    await assert.rejects(send(item), { code: 'STALE_CALL' });
  await assert.rejects(send(ITEM, Date.parse(ITEM.respond_by!)), { code: 'STALE_CALL' });
  await assert.rejects(send(ITEM, null), { code: 'STALE_CALL' });
  assert.equal(server.calls.length, 0);
  await send(ITEM);
  const [method, path, options] = server.calls[0] as [string, string, { body: unknown; idempotencyKey: string }];
  assert.deepEqual([method, path, options.body, options.idempotencyKey], ['POST', '/customer/dispatch-proposals/prop%201/responses', { version: 1, decision: 'ACCEPTED' }, 'key-1']);
});
