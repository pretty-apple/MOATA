import { test } from 'node:test';
import assert from 'node:assert/strict';
import { arrivalBody, cancellation, recoveryBody, verifyArrival, type Recovery } from './actions.ts';

test('확인한 금액과 순번만 전송하며 배정 교체, 수수료 누락과 출발 후 취소는 차단한다', () => {
  const call = { call_id: 'C', trip_id: 'T', status: 'CONFIRMED', state_version: 0 };
  const price = { can_cancel: true, fee_krw: 1200, fee_reason: 'LATE', today_cancel_count: 1, will_be_restricted: false, restricted_until: null };
  assert.deepEqual(cancellation(call, 'T', price, 'LONG_WAIT'), { reason: 'LONG_WAIT', trip_id: 'T', confirmed_fee_krw: 1200, state_version: 0 });
  assert.throws(() => cancellation(call, 'X', price, 'ETC'));
  assert.throws(() => cancellation(call, 'T', { ...price, fee_krw: NaN }, 'ETC'));
  assert.throws(() => cancellation({ ...call, status: 'BOARDED' }, 'T', price, 'ETC'));
  assert.equal(cancellation({ ...call, status: 'REQUESTED', trip_id: null }, null, { ...price, fee_krw: 0 }, 'ETC').confirmed_fee_krw, 0);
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

test('승차장 교체 후 옛 도착 정보를 버리고 서버 시각으로 도착 예정을 계산한다', () => {
  const arrival = { call_id: 'C', proposal_id: 'P', members: [], arrived_count: 0, total_count: 0 };
  assert.throws(() => verifyArrival(arrival, 'C', 'P2'));
  assert.equal(verifyArrival(arrival, 'C', null).proposal_id, 'P');
  assert.deepEqual(arrivalBody(null, null), { type: 'ASK' });
  assert.equal(arrivalBody(3, 0).expected_arrival_at, new Date(180000).toISOString());
});
