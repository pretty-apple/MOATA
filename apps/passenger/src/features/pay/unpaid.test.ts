import assert from 'node:assert/strict';
import { test } from 'node:test';

import { findUnpaidTrip } from './unpaid.ts';

const setup = (trips: object[], held: string[] = [], settled: Record<string, string> = {}) => {
  const asked: string[] = [];
  const request = (async (_: string, path: string) => {
    asked.push(path);
    if (path.startsWith('/customer/trips?')) {
      const page = Number(new URLSearchParams(path.split('?')[1]).get('page'));
      return { items: trips.slice((page - 1) * 20, page * 20), page, size: 20, total_count: trips.length };
    }
    return { status: settled[path.split('/')[3]] ?? 'UNPAID', is_billing_held: held.some((id) => path.includes(id)), payments: [] };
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

test('보류된 요금이 첫 페이지를 채워도 다음 페이지에서 찾는다', async () => {
  const held = Array.from({ length: 20 }, (_, i) => `H-${i}`);
  const trips = held.map((id) => trip(id, 'UNPAID'));
  assert.equal(await findUnpaidTrip(setup([...trips, trip('T-1', 'UNPAID')], held).request), 'T-1');
  assert.equal(await findUnpaidTrip(setup(trips, held).request), null);
});

test('미납은 앞에 모여 오므로 미납이 아닌 이용이 나오면 다음 페이지를 읽지 않는다', async () => {
  const { request, asked } = setup(Array.from({ length: 45 }, (_, i) => trip(`T-${i}`, 'PAID')));
  assert.equal(await findUnpaidTrip(request), null);
  assert.equal(asked.length, 1);
});

test('목록을 읽은 뒤 냈거나 취소된 요금은 건너뛴다', async () => {
  const trips = [trip('T-1', 'UNPAID'), trip('T-2', 'UNPAID'), trip('T-3', 'UNPAID')];
  assert.equal(await findUnpaidTrip(setup(trips, [], { 'T-1': 'PAID', 'T-2': 'VOIDED' }).request), 'T-3');
});
