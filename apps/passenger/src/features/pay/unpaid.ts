import type { Api } from '@moata/shared/src/api.ts';

import type { TripPage, TripReceipt } from './api.ts';
import { getPayState } from './fare.ts';

const SKIPPED = ['HELD', 'PAID', 'VOIDED'];

export async function findUnpaidTrip(request: Api['request']): Promise<string | null> {
  for (let page = 1; ; page++) {
    const { items, size, total_count } = await request<TripPage>('GET', `/customer/trips?filter=ALL&page=${page}`);
    for (const { trip_id, share_status } of items) {
      if (share_status !== 'UNPAID') return null;
      if (!trip_id) continue;
      const receipt = await request<TripReceipt>('GET', `/customer/trips/${encodeURIComponent(trip_id)}/receipt`);
      if (!SKIPPED.includes(getPayState(receipt))) return trip_id;
    }
    if (!items.length || page * size >= total_count) return null;
  }
}
