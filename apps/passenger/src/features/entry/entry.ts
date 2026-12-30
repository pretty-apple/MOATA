export type Target = { type: string; id: string | null };

const KEY = 'moata-entry';
const ENTRY: Record<string, string> = { INVITATION: 'invitations', CALL: 'calls', TRIP: 'me/trips' };
const STAGE: Record<string, 'PICKUP' | 'PROPOSAL' | 'ENDED' | 'MATCHING'> = { ASSIGNED: 'PICKUP', WAITING_REPRESENTATIVES: 'PROPOSAL', ENDED: 'ENDED' };

let pending = globalThis.sessionStorage?.getItem(KEY) ?? null;

export const pendingPath = () => pending;

export function setPendingPath(path: string | null) {
  pending = path;
  if (path) globalThis.sessionStorage?.setItem(KEY, path);
  else globalThis.sessionStorage?.removeItem(KEY);
}

export const pathOf = (target: Target | null) => (target?.id && ENTRY[target.type] ? `/${ENTRY[target.type]}/${encodeURIComponent(target.id)}` : null);

export const stageOf = (dispatchStatus: string) => STAGE[dispatchStatus] ?? 'MATCHING';
