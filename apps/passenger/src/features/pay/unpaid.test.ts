import assert from 'node:assert/strict';
import { test } from 'node:test';

import { findUnpaidTrip } from './unpaid.ts';

const setup = (trips: object[], held: string[] = []) => {
  const asked: string[] = [];
  const request = (async (_: string, path: string) => {
    asked.push(path);
    if (path.startsWith('/customer/trips?')) return { items: trips, page: 1, size: 20, total_count: trips.length };
    return { status: 'UNPAID', is_billing_held: held.some((id) => path.includes(id)), payments: [] };
  }) as never;
  return { request, asked };
};
const trip = (trip_id: string | null, share_status: string | null) => ({ trip_id, share_status });

test('내지 않은 요금이 있으면 그 운행을 찾는다', async () => {
  assert.equal(await findUnpaidTrip(setup([trip('T-1', 'UNPAID'), trip('T-2', 'PAID')]).request), 'T-1');
});

test('다 냈거나 정산 전이거나 취소된 이용뿐이면 영수증을 읽지 않는다', async () => {
  const { request, asked } = setup([trip('T-1', 'PAID'), trip('T-2', null), trip(null, null), trip('T-3', 'VOIDED')]);
  assert.equal(await findUnpaidTrip(request), null);
  assert.equal(asked.length, 1);
});

test('청구가 보류된 요금은 건너뛰고 그다음 것을 찾는다', async () => {
  const trips = [trip('T-1', 'UNPAID'), trip('T-2', 'UNPAID')];
  assert.equal(await findUnpaidTrip(setup(trips, ['T-1']).request), 'T-2');
  assert.equal(await findUnpaidTrip(setup(trips, ['T-1', 'T-2']).request), null);
});
