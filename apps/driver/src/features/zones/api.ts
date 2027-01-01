import { ApiError } from '@moata/shared';

import { api } from '../auth/api';
import type { Position } from '../navigation/guide';
import type { Directions } from '../trip/guidance';
import type { Zone } from './rules';

export const listZones = () => api.request<{ items: Zone[] }>('GET', '/driver/pickup-zones').then(({ items }) => items);

export async function readZoneRoute(zoneId: string, { lat, lng, heading }: Position) {
  const route = await api.request<Directions>('POST', `/driver/pickup-zones/${encodeURIComponent(zoneId)}/route`, {
    body: { lat, lng, heading_degrees: heading === null ? null : Math.round(heading) % 360 },
  });
  if (route.status !== 'OK') throw new ApiError(0, route.status, '경로를 찾지 못했어요');
  return route;
}
