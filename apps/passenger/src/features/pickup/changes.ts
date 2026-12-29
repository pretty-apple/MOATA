import { ApiError, type Api } from '@moata/shared/src/api.ts';
import type { Watch } from '@moata/shared/src/deadline.ts';
import type { StreamEvent } from '@moata/shared/src/sequence.ts';
import { createSynced } from '@moata/shared/src/synced.ts';

import { available, stale, type Alternative, type Changes } from './actions.ts';

type State = { data: Changes | null; error: string };

export const isPending = (data: Changes | null) => !!data?.alternatives.length;

export const watchOf = (data: Changes | null, isBlocked: boolean): Watch => ({
  every: isBlocked || isPending(data) ? 10_000 : null, deadline: data?.alternatives[0]?.expires_at ?? null,
});

const isShown = (item: Alternative) =>
  !!item.pickup?.name && !!item.proposal_id && Number.isInteger(item.version) && Number.isFinite(Date.parse(item.pickup_at)) && Number.isFinite(Date.parse(item.expires_at)) &&
  [item.walk_seconds, item.wait_seconds, item.party_fare_estimate_krw].every(Number.isFinite);

export function createChanges({ request, callId }: { request: Api['request']; callId: string }) {
  async function read(): Promise<Changes | null> {
    try {
      const data = await request<Changes>('GET', `/customer/calls/${encodeURIComponent(callId)}/pickup-alternatives`);
      if (data.call_id !== callId || !Array.isArray(data.alternatives) || !data.alternatives.every(isShown))
        throw new ApiError(0, 'UNSTABLE', '승차장 변경 내용을 확인하지 못했어요. 다시 확인해 주세요.');
      return data;
    } catch (e) {
      if (e instanceof ApiError && e.code === 'PICKUP_CHANGE_NOT_AVAILABLE') return null;
      throw e;
    }
  }
  const store = createSynced({ data: null, error: '' } as State, read, (data) => store.set({ data }));
  return {
    ...store,
    onEvent({ type, scope, scope_id }: StreamEvent) {
      if (type === 'auth.ok' || (type.startsWith('pickup.') && scope === 'CALL' && scope_id === callId)) void store.load();
    },
  };
}

export async function respond({ request, now }: { request: Api['request']; now: () => number | null }, item: Alternative, decision: 'ACCEPTED' | 'DECLINED', idempotencyKey: string) {
  const isOpen = () => item.respond_by !== null && available(item.respond_by, now());
  if (!item.is_representative || !item.is_consent_required || item.decision || !isOpen()) stale();
  await request('POST', `/customer/dispatch-proposals/${encodeURIComponent(item.proposal_id)}/responses`, {
    body: { version: item.version, decision }, idempotencyKey, canResend: isOpen,
  });
}
