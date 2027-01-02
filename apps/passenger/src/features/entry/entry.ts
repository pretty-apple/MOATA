export type Target = { type: string; id: string | null };

const KEY = 'moata-entry';
const ENTRY: Record<string, string> = { INVITATION: 'invitations', CALL: 'calls', TRIP: 'me/trips', CASE: 'me/support' };
const RESTRICTIONS = ['SANCTION', 'APPEAL'];
const STAGE: Record<string, 'PICKUP' | 'PROPOSAL' | 'ENDED' | 'MATCHING'> = { ASSIGNED: 'PICKUP', WAITING_REPRESENTATIVES: 'PROPOSAL', ENDED: 'ENDED' };

let pending = globalThis.sessionStorage?.getItem(KEY) ?? null;

export const pendingPath = () => pending;

export function setPendingPath(path: string | null) {
  pending = path;
  if (path) globalThis.sessionStorage?.setItem(KEY, path);
  else globalThis.sessionStorage?.removeItem(KEY);
}

export function pathOf(target: Target | null) {
  if (!target?.id) return null;
  if (RESTRICTIONS.includes(target.type)) return '/me/restrictions';
  return ENTRY[target.type] ? `/${ENTRY[target.type]}/${encodeURIComponent(target.id)}` : null;
}

export const stageOf = (dispatchStatus: string) => STAGE[dispatchStatus] ?? 'MATCHING';
