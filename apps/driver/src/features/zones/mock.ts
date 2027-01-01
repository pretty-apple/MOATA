import { ApiError, type Api } from '@moata/shared/src/api.ts';

import type { Recommendation } from './recommendation.ts';
import type { Zone } from './rules.ts';

const FIRST_MS = 8000;
const AGAIN_MS = 120_000;
const KEPT_MS = 60_000;

/** 추천 조회와 응답만 앱 안에서 흉내 낸다. 나머지 요청은 그대로 서버로 보낸다. */
export function createMock(request: Api['request'], now: () => number): Api['request'] {
  let current: Recommendation | null = null;
  let nextAt: number | null = null;
  let count = 0;
  const fake = async (method: string, path: string, options?: { body?: unknown }) => {
    if (method === 'POST') {
      const { decision } = options?.body as { decision: 'ACCEPT' | 'DECLINE' };
      if (!current || !path.includes(`/${current.recommendation_id}/`)) throw new ApiError(409, 'RECOMMENDATION_EXPIRED', '추천 시간이 지났어요.');
      if (decision === 'ACCEPT') current = { ...current, status: 'ACCEPTED' };
      else {
        current = null;
        nextAt = now() + AGAIN_MS;
      }
      return {};
    }
    if (current?.status === 'OFFERED' && Date.parse(current.expires_at!) <= now()) {
      current = null;
      nextAt = now() + AGAIN_MS;
    }
    nextAt ??= now() + FIRST_MS;
    if (current || now() < nextAt) return current;
    const { items } = await request<{ items: Zone[] }>('GET', '/driver/pickup-zones');
    const open = items.filter((zone) => !zone.is_closed);
    if (!open.length) return null;
    current = {
      recommendation_id: `mock-${now()}-${++count}`, status: 'OFFERED', expires_at: new Date(now() + KEPT_MS).toISOString(), pickup_zone: open[count % open.length],
      reasons: ['곧 행사가 끝나 승객이 늘어요', '시험용으로 만든 추천이에요'], expected_people: 40, distance_meters: null, drive_seconds: null, is_replay: true,
    };
    return current;
  };
  return ((method: string, path: string, options?: object) =>
    path.startsWith('/driver/zone-recommendations/') ? fake(method, path, options) : request(method as 'GET', path, options)) as Api['request'];
}
