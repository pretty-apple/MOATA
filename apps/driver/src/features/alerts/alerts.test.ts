import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { Current } from '../offer/offer.ts';
import type { Me } from '../shift/duty.ts';
import { alertsOf } from './alerts.ts';

const SHIFT = { shift_id: 's1', vehicle_id: 'v1', duty_status: 'ONLINE' as const, online_at: '' };
const ME: Me = {
  driver_id: 'd1', name: '김모아', account_status: 'ACTIVE', approval_status: 'APPROVED', is_pool_dispatch_enabled: true, shift: SHIFT,
  vehicle: { vehicle_id: 'v1', plate_number: '서울 32바 4821', model: null, color: null, taxi_type: 'MEDIUM', capacity: 4 },
};
const place = (name: string) => ({ pickup_zone_id: name, name, bay_id: 'b', bay_name: '1번 칸', lat: 37.5, lng: 127 });
const AT = '2027-01-01T00:00:00Z';
const request = { proposal_id: 'p1', version: 1, attempt_no: 1, respond_by: AT, pickup: place('남문 승차장'), dropoff_areas: [] };
const change = {
  proposal_id: 'p2', version: 1, attempt_no: 1, reason: '', current: place('남문 승차장'), pickup: place('동문 승차장'), pickup_at: AT, respond_by: AT,
  decision: null, consent: { required_count: 0, waiting_count: 0 },
};
const trip = { trip_id: 't1', trip_status: 'ASSIGNED' };
const now = (more: object) => ({ server_time: AT, duty_status: 'ONLINE', state_version: 1, pending_request: null, trip: null, ...more }) as unknown as Current;
const keys = (more: Partial<Parameters<typeof alertsOf>[0]>) =>
  alertsOf({ me: ME, current: now({}), error: '', locationProblem: '', notice: '', ...more }).map(({ key }) => key);

test('확인할 일이 없으면 알림도 없다', () => {
  assert.deepEqual(keys({}), []);
  assert.deepEqual(keys({ me: null, current: null }), []);
  assert.deepEqual(keys({ current: now({ trip }) }), []);
});

test('배차 요청을 누르면 그 요청을 연다', () => {
  const [alert] = alertsOf({ me: ME, current: now({ pending_request: request }), error: '', locationProblem: '', notice: '' });
  assert.equal(alert.sub, '남문 승차장');
  assert.deepEqual(alert.to, { pathname: '/offer/[id]', params: { id: 'p1' } });
});

test('승차장 변경 제안은 답하기 전까지만 보인다', () => {
  assert.deepEqual(keys({ current: now({ trip, pickup_change: change }) }), ['change']);
  assert.deepEqual(keys({ current: now({ trip, pickup_change: { ...change, decision: 'ACCEPTED' } }) }), []);
});

test('문제와 안내는 급한 것 뒤에 이어 보인다', () => {
  assert.deepEqual(keys({ current: now({ pending_request: request }), notice: '배정이 취소됐어요.', locationProblem: '권한이 없어요.', error: '연결 실패' }), ['request', 'notice', 'location', 'error']);
  assert.deepEqual(keys({ me: { ...ME, shift: null, vehicle: null } }), ['blocked']);
});
