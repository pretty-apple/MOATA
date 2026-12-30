import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { CallDetail, Current } from '../call-recovery/recovery.ts';
import { afterRematch, createRematchChoice, createRematchChoices, isRefused, isUnsaved, rematchBody, type Offer } from './rematch-return.ts';

const NOW = Date.parse('2026-12-29T07:00:00Z');
const SHOWN = { callId: 'C1', tripId: 'T1', version: 4 };
const offer = (over: Partial<Offer> = {}): Offer => ({
  call_id: 'C1', trip_id: 'T1', state_version: 4, situation: 'OTHER_PARTY_CANCELED', remaining_passenger_count: 1,
  party_fare_estimate_krw: null, party_fare_cap_krw: 9000, options: ['REMATCH', 'FREE_CANCEL'], decide_by: '2026-12-29T07:05:00Z', ...over,
});

test('서버가 준 재탐색만, 보던 호출·운행·버전과 기한 안에서 만든다', () => {
  assert.deepEqual(rematchBody(offer(), SHOWN, NOW), { decision: 'REMATCH', state_version: 4 });
  assert.deepEqual(rematchBody(offer({ party_fare_cap_krw: 0 }), SHOWN, NOW), { decision: 'REMATCH', state_version: 4 });
  for (const [data, now] of [
    [offer({ decide_by: null }), NOW], [offer({ decide_by: null }), null], [offer({ decide_by: undefined }), NOW],
    [offer({ party_fare_cap_krw: null }), NOW], [offer({ party_fare_cap_krw: undefined }), NOW], [offer({ party_fare_cap_krw: -1 }), NOW],
    [offer({ party_fare_cap_krw: 1.5 }), NOW], [offer({ party_fare_cap_krw: 2 ** 53 }), NOW],
    [offer({ options: ['FREE_CANCEL'] }), NOW], [offer({ options: [] }), NOW], [offer({ options: undefined }), NOW],
    [offer({ call_id: 'C2' }), NOW], [offer({ trip_id: 'T0' }), NOW], [offer({ state_version: 3 }), NOW],
    [offer(), NOW + 300_000], [offer(), null], [offer({ decide_by: 'x' }), NOW],
  ] as const) {
    assert.equal(rematchBody(data as Offer, SHOWN, now), null, JSON.stringify([data, now]));
  }
});

test('연타는 한 번만 고르고, 결과를 모를 때만 같은 키와 본문을 다시 준다', () => {
  let keys = 0;
  const choice = createRematchChoice(() => `key-${++keys}`);
  const pick = (data = offer(), shown = SHOWN) => choice.pick(data, shown, NOW);
  const first = pick()!;
  assert.deepEqual(first, { key: 'key-1', body: { decision: 'REMATCH', state_version: 4 }, ...SHOWN });
  assert.equal(pick(), null);
  choice.unknown(first);
  const again = pick()!;
  assert.deepEqual(again, first);
  choice.rejected(again);
  const fresh = pick()!;
  assert.equal(fresh.key, 'key-2');
  choice.unknown(fresh);
  assert.equal(pick(offer({ state_version: 5 }), { ...SHOWN, version: 5 })!.key, 'key-3');
});

test('호출·운행이 맞는 성공만 받아들이고 같은 선택을 다시 만들지 않는다', () => {
  let keys = 0;
  const choice = createRematchChoice(() => `key-${++keys}`);
  let command = choice.pick(offer(), SHOWN, NOW)!;
  const ok = { call_id: 'C1', trip_id: 'T1', decision: 'REMATCH', call_status: 'CONFIRMED' };
  for (const bad of [null, {}, { ...ok, call_id: 'C2' }, { ...ok, trip_id: 'T0' }, { ...ok, decision: 'FREE_CANCEL' }]) {
    assert.equal(choice.done(command, bad), false, JSON.stringify(bad));
    const retry = choice.pick(offer(), SHOWN, NOW)!;
    assert.deepEqual(retry, command);
    command = retry;
  }
  assert.equal(choice.done(command, ok), true);
  assert.equal(choice.pick(offer(), SHOWN, NOW), null);
});

const call = (over: object = {}) => ({
  call_id: 'C1', mode: 'EXTERNAL_POOL', status: 'REQUESTED', origin: null, destination: null, headcount: 1,
  requested_at: '2026-12-29T06:00:00Z', wait_limit_at: null, state_version: 5, ...over,
});
const detail = (over: object = {}) => ({ ...call(over), condition: null, agreed_cap_krw: null, trip_id: null, end_reason: null, ...over }) as CallDetail;
const current = (over: object = {}, more: object = {}) =>
  ({ call: call(over), active_proposal: null, trip: null, my_ride: null, server_time: '2026-12-29T07:00:00Z', ...more }) as Current;
const on = (tripId: string) => afterRematch(
  detail({ status: 'CONFIRMED', trip_id: tripId }),
  current({ status: 'CONFIRMED' }, { trip: { trip_id: tripId, status: 'ASSIGNED' }, my_ride: { participant_id: 'P', status: 'WAITING' } }),
  'T1');

test('재탐색 뒤에는 이전 운행을 다시 열지 않고 새 배정과 유효한 제안만 넘긴다', () => {
  assert.equal(afterRematch(detail(), current(), 'T1').stage, 'SEARCHING');
  const proposal = { proposal_id: 'N', status: 'REP_PENDING', expires_at: '2026-12-29T07:01:00Z', decision: null };
  assert.equal(afterRematch(detail(), current({}, { active_proposal: proposal }), 'T1').stage, 'PROPOSAL');
  assert.deepEqual(on('T1'), { stage: 'RECHECK', callId: 'C1' });
  assert.deepEqual(on('T2'), { stage: 'PICKUP', callId: 'C1', tripId: 'T2' });
});

const OK = { call_id: 'C1', trip_id: 'T1', decision: 'REMATCH', call_status: 'CONFIRMED' };

test('이전 시도의 늦은 결과는 재시도 중이거나 성공한 상태를 바꾸지 않는다', () => {
  let keys = 0;
  const choice = createRematchChoice(() => `key-${++keys}`);
  const pick = () => choice.pick(offer(), SHOWN, NOW);
  const first = pick()!;
  choice.unknown(first);
  const retry = pick()!;
  choice.unknown(first);
  choice.rejected(first);
  assert.equal(choice.done(first, null), false);
  assert.equal(pick(), null); // 재시도가 아직 가는 중이다
  assert.equal(choice.done(first, OK), true); // 늦게라도 온 성공은 성공이다
  choice.unknown(retry);
  choice.rejected(retry);
  assert.equal(pick(), null);
});

test('더 낮은 버전이나 다른 호출의 선택이 미결 명령의 키를 덮지 않는다', () => {
  let keys = 0;
  const choice = createRematchChoice(() => `key-${++keys}`);
  const first = choice.pick(offer(), SHOWN, NOW)!;
  choice.unknown(first);
  assert.equal(choice.pick(offer({ state_version: 3 }), { ...SHOWN, version: 3 }, NOW), null);
  const other = choice.pick(offer({ call_id: 'C2' }), { ...SHOWN, callId: 'C2' }, NOW)!;
  choice.unknown(other);
  assert.equal(choice.pick(offer(), SHOWN, NOW)!.key, first.key);
});

test('ID·버전이 불완전하거나 없는 날짜면 만들지도 열지도 않는다', () => {
  for (const id of ['', '  ', undefined, 17] as never[]) {
    assert.equal(rematchBody(offer({ call_id: id }), { ...SHOWN, callId: id }, NOW), null, `call ${String(id)}`);
    assert.equal(rematchBody(offer({ trip_id: id }), { ...SHOWN, tripId: id }, NOW), null, `trip ${String(id)}`);
    assert.equal(afterRematch(detail(), current(), id).stage, 'RECHECK', `old ${String(id)}`);
    const bad = { proposal_id: id, status: 'REP_PENDING', expires_at: '2026-12-29T07:01:00Z', decision: null };
    assert.notEqual(afterRematch(detail(), current({}, { active_proposal: bad }), 'T1').stage, 'PROPOSAL', `proposal ${String(id)}`);
  }
  assert.equal(on('  ').stage, 'RECHECK');
  assert.equal(afterRematch(detail({ state_version: undefined }), current({ state_version: undefined }), 'T1').stage, 'RECHECK');
  for (const at of ['2027-02-30T07:00:00Z', '2027-01-01', '2027-01-01T07:00:00+24:00']) {
    assert.equal(rematchBody(offer({ decide_by: at }), SHOWN, NOW), null, at);
    const proposal = { proposal_id: 'N', status: 'REP_PENDING', expires_at: at, decision: null };
    assert.notEqual(afterRematch(detail(), current({}, { active_proposal: proposal }), 'T1').stage, 'PROPOSAL', at);
  }
});

test('거절로 키를 버려도 본 버전과 운행은 남아 옛 화면을 받지 않는다', () => {
  let keys = 0;
  const choice = createRematchChoice(() => `key-${++keys}`);
  const at = (version: number, tripId = 'T1') => choice.pick(offer({ state_version: version, trip_id: tripId }), { ...SHOWN, version, tripId }, NOW);
  choice.unknown(at(4)!);
  choice.rejected(at(5)!);
  assert.equal(at(4), null);
  assert.equal(at(5, 'T2'), null); // 같은 버전인데 운행이 다르면 어긋난 화면이다
  const again = at(5)!;
  assert.equal(again.key, 'key-3');
  choice.rejected(again);
  assert.equal(at(4), null);
  assert.equal(at(6, 'T2')!.key, 'key-4');
});

test('명령을 만들지 못해도 확인한 더 높은 버전은 기억하고, 어긋난 입력은 기억하지 않는다', () => {
  const setup = () => {
    let keys = 0;
    const choice = createRematchChoice(() => `key-${++keys}`);
    const at = (version: number, over: Partial<Offer> = {}, tripId = 'T1') =>
      choice.pick(offer({ state_version: version, trip_id: tripId, ...over }), { ...SHOWN, version, tripId }, NOW);
    return { choice, at };
  };
  const sending = setup();
  const first = sending.at(4)!;
  assert.equal(sending.at(5, {}, 'T2'), null); // 가는 중이라 못 보낸다
  sending.choice.rejected(first);
  assert.equal(sending.at(4), null);

  for (const over of [{ options: ['FREE_CANCEL'] }, { decide_by: '2026-12-29T06:59:00Z' }] as Partial<Offer>[]) {
    const { choice, at } = setup();
    choice.unknown(at(4)!);
    assert.equal(at(5, over), null);
    assert.equal(at(4), null, JSON.stringify(over));
  }

  const { choice, at } = setup();
  choice.unknown(at(4)!);
  for (const over of [{ state_version: 9 }, { call_id: 'C9' }, { trip_id: 'T9' }] as Partial<Offer>[]) assert.equal(at(5, over), null);
  assert.equal(at(4)!.key, 'key-1');
});

test('같은 로그인이면 결과를 모르는 선택을 이어 가고, 로그인이 바뀌면 앞 계정의 선택을 버린다', () => {
  let keys = 0;
  const choiceOf = createRematchChoices(() => `key-${++keys}`);
  const first = choiceOf(1).pick(offer(), SHOWN, NOW)!;
  choiceOf(1).unknown(first);
  assert.deepEqual(choiceOf(1).pick(offer(), SHOWN, NOW), first);
  assert.equal(choiceOf(2).pick(offer(), SHOWN, NOW)!.key, 'key-2');
  assert.equal(choiceOf(1).pick(offer(), SHOWN, NOW)!.key, 'key-3');
});

test('저장되지 않았다고 답한 거절만 구별하고 통신 실패·시간 초과·서버 오류는 결과를 모른다', () => {
  assert.deepEqual([400, 401, 403, 409, 429].filter(isUnsaved), [400, 401, 403, 409, 429]);
  assert.deepEqual([0, 200, 408, 500, 502, 504].filter(isUnsaved), []);
});

test('접수됐거나 결과를 모르는 동안, 그리고 미결을 다시 보내는 중에 이전 운행을 붙잡고 바뀔 때만 알린다', () => {
  const choice = createRematchChoice(() => 'key');
  let told = 0;
  const stop = choice.subscribe(() => told++);
  const pick = () => choice.pick(offer(), SHOWN, NOW)!;
  const held = () => choice.heldOf('C1')?.command.tripId ?? null;
  const first = pick();
  assert.deepEqual([held(), choice.isRetry(first), told], [null, false, 0]); // 첫 전송 중에는 아직 숨길 근거가 없다
  choice.unknown(first);
  assert.deepEqual([held(), told], ['T1', 1]);
  const again = pick();
  assert.deepEqual([held(), choice.isRetry(again), told], ['T1', true, 1]);
  choice.unknown(again);
  assert.deepEqual([held(), told], ['T1', 1]);
  const refused = pick();
  choice.rejected(refused);
  assert.deepEqual([held(), told], [null, 2]);
  assert.equal(choice.done(pick(), OK), true);
  assert.deepEqual([held(), choice.heldOf('C1')?.status, choice.heldOf('C2'), told], ['T1', 'DONE', null, 3]);
  stop();
});

test('미결은 새로 읽은 선택지가 더는 저장될 수 없다고 할 때만 풀고, 접수된 선택은 풀지 않는다', () => {
  const setup = () => {
    const choice = createRematchChoice(() => 'key');
    const command = choice.pick(offer(), SHOWN, NOW)!;
    return { choice, command };
  };
  for (const [over, isSettled] of [
    [{}, false], [{ state_version: 3, options: [] }, false], [{ trip_id: 'T2', state_version: 9 }, false], [{ call_id: 'C2', state_version: 9 }, false],
    [{ state_version: undefined }, false], [{ options: undefined }, false],
    [{ options: ['DEPART_WITH_REMAINING', 'FREE_CANCEL'], decide_by: null }, true], [{ options: [] }, true], [{ state_version: 5 }, true],
  ] as [Partial<Offer>, boolean][]) {
    const { choice, command } = setup();
    choice.unknown(command);
    assert.equal(choice.settle(offer(over)), isSettled, JSON.stringify(over));
    assert.equal(choice.heldOf('C1') === null, isSettled, JSON.stringify(over));
  }
  const { choice, command } = setup();
  assert.equal(choice.settle(offer({ state_version: 5 })), false); // 아직 가는 중이다
  choice.done(command, OK);
  assert.equal(choice.settle(offer({ state_version: 5 })), false);
  choice.overruled('C1', 'T1');
  assert.equal(choice.heldOf('C1')?.status, 'DONE');
  const departed = setup();
  departed.choice.unknown(departed.command);
  departed.choice.overruled('C1', 'T2');
  assert.equal(departed.choice.heldOf('C1')?.status, 'UNKNOWN');
  departed.choice.overruled('C1', 'T1');
  assert.equal(departed.choice.heldOf('C1'), null);
});

test('미결을 다시 보낸 뒤에는 서버의 409만 저장되지 않았다는 답으로 본다', () => {
  const at = (status: number, code = 'X') => ({ status, code });
  for (const e of [at(400), at(401), at(403), at(409), at(409, 'NOT_RESENT'), at(429)]) assert.equal(isRefused(e, false), true, JSON.stringify(e));
  for (const e of [at(400), at(401), at(403), at(408), at(409, 'NOT_RESENT'), at(429), at(500), at(0)]) assert.equal(isRefused(e, true), false, JSON.stringify(e));
  assert.equal(isRefused(at(409, 'STATE_VERSION_CONFLICT'), true), true);
  for (const e of [at(0), at(408), at(500)]) assert.equal(isRefused(e, false), false, JSON.stringify(e));
});

test('서버 응답은 호출·선택·호출 상태로 확인하고 운행 ID와 상태 버전은 요구하지 않는다', () => {
  const saved = { call_id: 'C1', decision: 'REMATCH', call_status: 'CONFIRMED' };
  for (const bad of [{ ...saved, call_status: undefined }, { ...saved, call_status: ' ' }, { ...saved, call_status: 'OK' }, { ...saved, call_status: 'BOARDED' }, { ...saved, call_status: 'COMPLETED' }, { ...saved, call_status: 'UNMATCHED' }, { ...saved, call_status: 'NO_SHOW' }, { ...saved, call_status: 'confirmed' }, { ...saved, call_status: 'CANCELED' }]) {
    const choice = createRematchChoice(() => 'key');
    assert.equal(choice.done(choice.pick(offer(), SHOWN, NOW)!, bad), false, JSON.stringify(bad));
  }
  const choice = createRematchChoice(() => 'key');
  assert.equal(choice.done(choice.pick(offer(), SHOWN, NOW)!, saved), true);
});
