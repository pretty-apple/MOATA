import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createArrivalInbox } from './arrival-received.ts';

const MINE = { session: 1, callId: 'C1', tripId: 'T1' };

/** 서버가 상대 호출에 보내는 모양(contact_api.send_arrival, outbox). */
function event(data: object = {}, over: object = {}) {
  return {
    event_id: 'E', type: 'message.received', scope: 'CALL', scope_id: 'C1', state_version: null, occurred_at: '2026-12-29T07:00:00Z',
    data: { kind: 'ARRIVAL', trip_id: 'T1', call_id: 'C1', arrival_update_id: 'AU-1', type: 'ASK', expected_arrival_at: null, sent_at: '2026-12-29T07:00:00Z', ...data },
    ...over,
  };
}
const REPLY = { arrival_update_id: 'AU-2', type: 'REPLY', expected_arrival_at: '2026-12-29T07:03:00Z', sent_at: '2026-12-29T07:00:10Z' };

test('두 일행이 질문과 답을 각자 받고 한 번만 표시한다', () => {
  const first = createArrivalInbox();
  const second = createArrivalInbox();
  const other = { session: 1, callId: 'C2', tripId: 'T1' };
  let changes = 0;
  second.subscribe(() => changes++);

  assert.equal(second.receive(event({ call_id: 'C2' }, { scope_id: 'C2' }), other), true);
  second.receive(event({ call_id: 'C2' }, { scope_id: 'C2', event_id: 'E2' }), other);
  first.receive(event(REPLY), MINE);

  assert.deepEqual(second.get(other), { ask: { id: 'AU-1', sentAt: '2026-12-29T07:00:00Z' } });
  assert.deepEqual(first.get(MINE), { reply: { id: 'AU-2', sentAt: REPLY.sent_at, expectedAt: REPLY.expected_arrival_at } });
  assert.equal(changes, 1);
  assert.equal(second.get(other), second.get(other));
});

test('도착 연락이 아니면 그대로 넘기고, 도착 연락은 본문이 있어도 기사 메시지로 넘기지 않는다', () => {
  const inbox = createArrivalInbox();
  const chat = { type: 'message.received', scope: 'CALL', scope_id: 'C1', data: { call_id: 'C1', message_id: 'M', body: '곧 도착', sent_at: 'x' } };
  assert.equal(inbox.receive(chat, MINE), false);
  assert.equal(inbox.receive({ type: 'auth.ok', data: undefined }, MINE), false);
  assert.equal(inbox.receive(event({ body: '섞인 본문' }), MINE), true);
  assert.equal(inbox.receive(event({ body: '섞인 본문', trip_id: 'T0' }), MINE), true);
  assert.equal(inbox.get(MINE).ask?.id, 'AU-1');
});

test('다른 호출·운행이나 형식이 틀린 연락은 버린다', () => {
  const inbox = createArrivalInbox();
  for (const bad of [
    event({}, { scope: 'SHIFT' }), event({}, { scope_id: 'C9' }), event({ call_id: 'C9' }), event({ trip_id: 'T0' }),
    event({ arrival_update_id: ' ' }), event({ arrival_update_id: 7 }), event({ type: 'HELLO' }), event({ sent_at: '1' }),
    event({ sent_at: '2026-02-30T07:00:00Z' }), event({ expected_arrival_at: '2026-12-29T07:03:00Z' }),
    event({ ...REPLY, expected_arrival_at: null }), event({ ...REPLY, expected_arrival_at: 'soon' }), event({}, { type: 'dispatch.assigned' }),
  ]) {
    inbox.receive(bad, MINE);
    assert.deepEqual(inbox.get(MINE), {}, JSON.stringify(bad));
  }
});

test('늦게 온 옛 연락은 최신 안내를 덮지 않는다', () => {
  const inbox = createArrivalInbox();
  inbox.receive(event(REPLY), MINE);
  inbox.receive(event({ ...REPLY, arrival_update_id: 'AU-0', sent_at: '2026-12-29T07:00:05Z', expected_arrival_at: '2026-12-29T07:09:00Z' }), MINE);
  assert.equal(inbox.get(MINE).reply?.id, 'AU-2');
  inbox.receive(event({ ...REPLY, arrival_update_id: 'AU-3', expected_arrival_at: '2026-12-29T07:05:00Z' }), MINE); // 같은 초의 다음 답
  assert.equal(inbox.get(MINE).reply?.id, 'AU-3');
  inbox.receive(event(REPLY), MINE); // 재연결로 다시 온 이전 답
  assert.equal(inbox.get(MINE).reply?.id, 'AU-3');
});

test('같은 배정의 재진입은 받은 것을 보이고, 배정 종료·계정 변경 뒤에는 지운다', () => {
  const inbox = createArrivalInbox();
  const fill = () => inbox.receive(event(), MINE);
  fill();
  assert.equal(inbox.get({ ...MINE }).ask?.id, 'AU-1');
  for (const other of [{ ...MINE, tripId: 'T2' }, { ...MINE, callId: 'C2' }, { ...MINE, session: 2 }]) assert.deepEqual(inbox.get(other), {});

  inbox.end(1, 'C9');
  assert.equal(inbox.get(MINE).ask?.id, 'AU-1');
  inbox.end(1, 'C1');
  assert.deepEqual(inbox.get(MINE), {});

  fill(); // 지운 뒤에는 같은 ID도 다시 받은 것이다
  inbox.keepSession(1);
  assert.equal(inbox.get(MINE).ask?.id, 'AU-1');
  inbox.keepSession(2);
  assert.deepEqual(inbox.get(MINE), {});
});

test('시차가 틀린 일시는 버리고 보이던 안내를 지킨다', () => {
  const inbox = createArrivalInbox();
  inbox.receive(event(REPLY), MINE);
  const shown = inbox.get(MINE);
  for (const bad of [
    { sent_at: '2026-12-29T07:00:00+24:00' }, { expected_arrival_at: '2026-12-29T07:03:00+09:60' },
    { sent_at: '2026-12-29T07:00:00-99:99' }, { expected_arrival_at: '2026-12-29T07:03:00+99:00' },
  ]) {
    inbox.receive(event({ ...REPLY, arrival_update_id: 'AU-9', ...bad }), MINE);
    assert.equal(inbox.get(MINE), shown, JSON.stringify(bad));
  }
  inbox.receive(event({ ...REPLY, arrival_update_id: 'AU-9', sent_at: '2026-12-29T16:00:20+09:00' }), MINE); // 버린 ID는 본 것이 아니다
  assert.equal(inbox.get(MINE).reply?.id, 'AU-9');
});

test('호출·운행 ID를 알 수 없으면 같아 보여도 표시하지 않는다', () => {
  const inbox = createArrivalInbox();
  for (const id of [undefined, '', '  ', 17]) {
    const ride = { ...MINE, tripId: id as never };
    inbox.receive(event({ trip_id: id }), ride);
    assert.deepEqual(inbox.get(ride), {}, String(id));
    const call = { ...MINE, callId: id as never };
    inbox.receive(event({ call_id: id }, { scope_id: id }), call);
    assert.deepEqual(inbox.get(call), {}, String(id));
  }
});

test('새 운행이 확정되면 같은 호출의 이전 운행 것만 지운다', () => {
  const inbox = createArrivalInbox();
  const other = { ...MINE, callId: 'C2' };
  inbox.receive(event(), MINE);
  inbox.receive(event({ call_id: 'C2' }, { scope_id: 'C2' }), other);
  inbox.keepTrip(1, 'C1', 'T1'); // 확인 중이었다가 같은 운행
  assert.equal(inbox.get(MINE).ask?.id, 'AU-1');
  inbox.keepTrip(1, 'C1', 'T2');
  assert.deepEqual(inbox.get(MINE), {});
  assert.equal(inbox.get(other).ask?.id, 'AU-1');
});

test('새 운행 ID를 알 수 없으면 받은 것을 지우지 않는다', () => {
  const inbox = createArrivalInbox();
  inbox.receive(event(), MINE);
  inbox.receive(event(REPLY), MINE);
  for (const id of [undefined, null, '', '  ', 17]) inbox.keepTrip(1, 'C1', id as never);
  assert.deepEqual(Object.keys(inbox.get(MINE)), ['ask', 'reply']);
});
