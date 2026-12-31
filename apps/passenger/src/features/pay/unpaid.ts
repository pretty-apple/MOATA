import type { Api } from '@moata/shared/src/api.ts';

import type { TripPage, TripReceipt } from './api.ts';
import { getPayState } from './fare.ts';

export async function findUnpaidTrip(request: Api['request']): Promise<string | null> {
  const { items } = await request<TripPage>('GET', '/customer/trips?filter=ALL&page=1');
  for (const { trip_id, share_status } of items) {
    if (share_status !== 'UNPAID' || !trip_id) continue;
    const receipt = await request<TripReceipt>('GET', `/customer/trips/${encodeURIComponent(trip_id)}/receipt`);
    if (getPayState(receipt) !== 'HELD') return trip_id;
  }
  return null;
}
