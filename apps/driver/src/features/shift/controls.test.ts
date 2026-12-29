import { test } from 'node:test';
import assert from 'node:assert/strict';
import { canCancel, canEnd, pickupParties } from './controls.ts';
import type { Current, Me } from './duty.ts';

const shift = { shift: { shift_id: 'S', duty_status: 'ONLINE' } } as Me;
const current: Current = { shift_id: 'S', server_time: '', state_version: 6, duty_status: 'ONLINE', pending_request: null, trip: null };

test('같은 근무에서 요청과 운행이 없을 때만 종료', () => {
  assert.ok(canEnd(shift, current));
  for (const patch of [{ shift_id: 'S2' }, { pending_request: {} }, { trip: {} }])
    assert.equal(canEnd(shift, { ...current, ...patch }), false);
});

test('운행 순번과 근무 순번을 분리하고 탑승 후에는 취소 차단', () => {
  const rider = { call_id: 'C', participant_id: 'P', status: 'WAITING' };
  const stops = [{ kind: 'PICKUP', passengers: [rider] }, { kind: 'DROPOFF', passengers: [rider] }];
  const trip = { stops, trip_id: 'T', state_version: 12, status: 'ASSIGNED' };
  const assigned = { ...current, duty_status: 'ASSIGNED' as const, trip };
  assert.equal(pickupParties(stops)[0].passengers.length, 1);
  assert.ok(canCancel(assigned, 'T', 12));
  assert.equal(canCancel(assigned, 'T', 6), false);
  assert.equal(canCancel(assigned, 'T2', 12), false);
  assert.ok(canCancel({ ...assigned, trip: { ...trip, state_version: undefined } }, 'T', 12));
  rider.status = 'BOARDED';
  assert.equal(canCancel(assigned, 'T', 12), false);
});
