import { ApiError, type Api } from '@moata/shared/src/api.ts';
import type { StreamEvent } from '@moata/shared/src/sequence.ts';
import { createKeys, createSynced, messageOf } from '@moata/shared/src/synced.ts';

import type { Zone } from './rules.ts';

export type Recommendation = {
  recommendation_id: string; status: 'OFFERED' | 'ACCEPTED' | 'DECLINED' | 'EXPIRED' | 'CLOSED'; expires_at: string | null; pickup_zone: Zone;
  reasons: string[]; expected_people: number | null; distance_meters: number | null; drive_seconds: number | null; is_replay: boolean;
};
type State = { current: Recommendation | null; until: string | null; isMissing: boolean; isSending: boolean; notice: string; error: string };
type Links = { request: Api['request']; now: () => number | null; newKey: () => string; canAsk: () => boolean };
export type RecommendationStore = ReturnType<typeof createRecommendation>;

export const LIMIT_MS = 30_000;
const CURRENT = '/driver/zone-recommendations/current';
const OVER = ['RECOMMENDATION_NOT_FOUND', 'RECOMMENDATION_EXPIRED', 'RECOMMENDATION_CLOSED'];

/** 배차 전에는 한 점이 아니라 지점 앞뒤 구역으로 안내한다 */
export const areaOf = (name: string) => (name.endsWith('구역') ? name : `${name} 구역`);

const isShown = (one: Recommendation | null | undefined): one is Recommendation =>
  !!one?.recommendation_id && (one.status === 'OFFERED' || one.status === 'ACCEPTED') && Number.isFinite(one.pickup_zone?.lat) && Number.isFinite(one.pickup_zone?.lng);

export function createRecommendation({ request, now, newKey, canAsk }: Links) {
  const keyFor = createKeys(newKey);
  const done = new Set<string>();
  const limits = new Map<string, string>();

  async function read(): Promise<{ current: Recommendation | null; isMissing: boolean }> {
    if (!canAsk()) return { current: null, isMissing: false };
    try {
      return { current: await request<Recommendation | null>('GET', CURRENT), isMissing: false };
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return { current: null, isMissing: true };
      throw e;
    }
  }

  function limitOf({ recommendation_id: id, expires_at }: Recommendation) {
    const expires = Date.parse(expires_at ?? '');
    const time = now();
    if (!limits.has(id) && time !== null) limits.set(id, new Date(Math.min(time + LIMIT_MS, Number.isNaN(expires) ? Infinity : expires)).toISOString());
    return limits.get(id) ?? expires_at;
  }

  const store = createSynced({ current: null, until: null, isMissing: false, isSending: false, notice: '', error: '' } as State, read, ({ current, isMissing }) => {
    const kept = isShown(current) && !(current.status === 'OFFERED' && done.has(current.recommendation_id)) ? current : null;
    store.set({ current: kept, isMissing, until: kept?.status === 'OFFERED' ? limitOf(kept) : null });
  });

  function close(id: string, notice = '') {
    done.add(id);
    if (store.get().current?.recommendation_id === id) store.set({ current: null, until: null, notice });
  }

  return {
    ...store,
    async reply(decision: 'ACCEPT' | 'DECLINE'): Promise<boolean> {
      const { current, isSending } = store.get();
      if (current?.status !== 'OFFERED' || isSending) return false;
      const { recommendation_id: id } = current;
      const path = `/driver/zone-recommendations/${encodeURIComponent(id)}/responses`;
      const body = { decision };
      store.set({ isSending: true, notice: '' });
      if (decision === 'DECLINE') close(id);
      try {
        await request('POST', path, { body, idempotencyKey: keyFor(path, body) });
        if (decision === 'ACCEPT') store.set({ current: { ...current, status: 'ACCEPTED' }, until: null });
      } catch (e) {
        if (e instanceof ApiError && OVER.includes(e.code)) close(id, decision === 'ACCEPT' ? messageOf(e) : '');
        else if (decision === 'ACCEPT') store.set({ notice: messageOf(e) });
      } finally {
        store.set({ isSending: false });
      }
      await store.load();
      const after = store.get().current;
      return after?.recommendation_id === id && after.status === 'ACCEPTED';
    },
    onEvent({ type }: StreamEvent) {
      if (type === 'auth.ok' || /^(zone|dispatch)\./.test(type)) void store.load();
    },
  };
}
