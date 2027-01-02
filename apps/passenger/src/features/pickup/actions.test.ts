import { test } from 'node:test';
import assert from 'node:assert/strict';
import { arrivalBody, cancellation, isRestricted, isShowing, limitRows, recoveryBody, verifyArrival, type Recovery } from './actions.ts';

test('확인한 금액과 순번만 전송하며 배정 교체, 수수료 누락과 출발 후 취소는 차단한다', () => {
  const call = { call_id: 'C', trip_id: 'T', status: 'CONFIRMED', state_version: 0 };
  const price = { can_cancel: true, fee_krw: 1200, fee_reason: 'LATE', today_cancel_count: 1, will_be_restricted: false, restricted_until: null };
  assert.deepEqual(cancellation(call, 'T', price, 'LONG_WAIT'), { reason: 'LONG_WAIT', trip_id: 'T', confirmed_fee_krw: 1200, state_version: 0 });
  assert.throws(() => cancellation(call, 'X', price, 'ETC'));
  assert.throws(() => cancellation(call, 'T', { ...price, fee_krw: NaN }, 'ETC'));
  assert.throws(() => cancellation({ ...call, status: 'BOARDED' }, 'T', price, 'ETC'));
  assert.equal(cancellation({ ...call, status: 'REQUESTED', trip_id: null }, null, { ...price, fee_krw: 0 }, 'ETC').confirmed_fee_krw, 0);
});

test('취소하기 전에 오늘 취소한 횟수와 막히는 시각을 알리고, 셀 수 없으면 없다고 하지 않는다', () => {
  const shown = (count: number | null, will: boolean | null, until: string | null) =>
    limitRows({ today_cancel_count: count, will_be_restricted: will, restricted_until: until }).map(([, value]) => value);
  assert.deepEqual(shown(0, false, null), ['0회', '없음']);
  assert.deepEqual(shown(2, true, '2027-01-02T14:00:00Z'), ['2회', '23:00까지']);
  assert.deepEqual(shown(null, null, null), ['확인 중', '확인 중']);
  assert.deepEqual(shown(null, true, '2027-01-02T14:00:00Z'), ['확인 중', '23:00까지']);
});

test('같은 번호의 정한 화면을 볼 때만 머물러 있다고 본다', () => {
  const at = (name: string, callId: string) => isShowing({ name, params: { callId } }, ['pickup', 'index'], 'C1');
  assert.deepEqual([at('pickup', 'C1'), at('index', 'C1'), at('pickup', 'C2'), at('benefits', 'C1')], [true, true, false, false]);
  assert.deepEqual([isShowing({ name: 'index' }, ['index'], 'C1'), isShowing(undefined, ['index'], 'C1')], [false, false]);
});

test('풀리는 시각이 지났으면 막혔다고 보지 않는다', () => {
  const at = new Date(5000).toISOString();
  assert.deepEqual([isRestricted(at, 4999), isRestricted(at, 5000), isRestricted(at, null), isRestricted(null, 1)], [true, false, true, false]);
});

test('복구 선택지와 마감, 남은 인원 및 요금 상한을 고정한다', () => {
  const offer: Recovery = { call_id: 'C', situation: 'OTHER_PARTY_CANCELED', remaining_passenger_count: 2,
    party_fare_estimate_krw: 20000, party_fare_cap_krw: 15000, state_version: 8, decide_by: new Date(5000).toISOString(),
    options: ['DEPART_WITH_REMAINING', 'FREE_CANCEL'] };
  assert.deepEqual(recoveryBody(offer, 'DEPART_WITH_REMAINING', 4999),
    { decision: 'DEPART_WITH_REMAINING', state_version: 8, confirmed_cap_krw: 15000, confirmed_headcount: 2 });
  assert.throws(() => recoveryBody(offer, 'REMATCH', 4999));
  assert.throws(() => recoveryBody(offer, 'FREE_CANCEL', 5000));
  assert.throws(() => recoveryBody({ ...offer, party_fare_cap_krw: null }, 'DEPART_WITH_REMAINING', 1));
});

test('재탐색과 함께 온 기한은 재탐색만 막고 출발과 무료 취소는 막지 않는다', () => {
  const offer: Recovery = { call_id: 'C', situation: 'OTHER_PARTY_CANCELED', remaining_passenger_count: 1,
    party_fare_estimate_krw: null, party_fare_cap_krw: 15000, state_version: 8, decide_by: new Date(5000).toISOString(),
    options: ['REMATCH', 'DEPART_WITH_REMAINING', 'FREE_CANCEL'] };
  assert.deepEqual(recoveryBody(offer, 'REMATCH', 4999), { decision: 'REMATCH', state_version: 8 });
  for (const now of [5000, null]) {
    assert.throws(() => recoveryBody(offer, 'REMATCH', now));
    assert.deepEqual(recoveryBody(offer, 'FREE_CANCEL', now), { decision: 'FREE_CANCEL', state_version: 8 });
    assert.equal(recoveryBody(offer, 'DEPART_WITH_REMAINING', now).decision, 'DEPART_WITH_REMAINING');
  }
});

test('재탐색은 유효한 기한과 요금 상한이 모두 있어야 하고, 출발과 무료 취소의 기한 규칙은 그대로다', () => {
  const offer: Recovery = { call_id: 'C', situation: 'OTHER_PARTY_CANCELED', remaining_passenger_count: 1,
    party_fare_estimate_krw: null, party_fare_cap_krw: 15000, state_version: 8, decide_by: '2026-12-29T07:05:00Z',
    options: ['REMATCH', 'DEPART_WITH_REMAINING', 'FREE_CANCEL'] };
  const now = Date.parse('2026-12-29T07:00:00Z');
  assert.deepEqual(recoveryBody({ ...offer, party_fare_cap_krw: 0 }, 'REMATCH', now), { decision: 'REMATCH', state_version: 8 });
  for (const decide_by of [null, undefined, '', 'x', '2027', '2027-01-01', '2027-02-30T07:00:00Z', '2027-01-01T07:00:00', '2026-12-29T07:00:00Z'] as never[]) {
    assert.throws(() => recoveryBody({ ...offer, decide_by }, 'REMATCH', now), `기한 ${String(decide_by)}`);
    assert.equal(recoveryBody({ ...offer, decide_by }, 'FREE_CANCEL', now).decision, 'FREE_CANCEL');
    assert.equal(recoveryBody({ ...offer, decide_by }, 'DEPART_WITH_REMAINING', now).decision, 'DEPART_WITH_REMAINING');
  }
  for (const party_fare_cap_krw of [null, undefined, -1, 1.5, NaN, Infinity, 2 ** 53, '9000'] as never[]) {
    assert.throws(() => recoveryBody({ ...offer, party_fare_cap_krw }, 'REMATCH', now), `상한 ${String(party_fare_cap_krw)}`);
    assert.equal(recoveryBody({ ...offer, party_fare_cap_krw }, 'FREE_CANCEL', now).decision, 'FREE_CANCEL');
  }
  // 재탐색이 없으면 기한이 비어 있어도 두 선택을 그대로 고른다
  const without: Recovery = { ...offer, options: ['DEPART_WITH_REMAINING', 'FREE_CANCEL'], decide_by: null };
  assert.equal(recoveryBody(without, 'FREE_CANCEL', null).decision, 'FREE_CANCEL');
  assert.equal(recoveryBody(without, 'DEPART_WITH_REMAINING', null).decision, 'DEPART_WITH_REMAINING');
});

test('승차장 교체 후 옛 도착 정보를 버리고 서버 시각으로 도착 예정을 계산한다', () => {
  const arrival = { call_id: 'C', proposal_id: 'P', members: [], arrived_count: 0, total_count: 0 };
  assert.throws(() => verifyArrival(arrival, 'C', 'P2'));
  assert.equal(verifyArrival(arrival, 'C', null).proposal_id, 'P');
  assert.deepEqual(arrivalBody(null, null), { type: 'ASK' });
  assert.equal(arrivalBody(3, 0).expected_arrival_at, new Date(180000).toISOString());
});
