import { ApiError, type Api } from '@moata/shared/src/api.ts';
import type { Watch } from '@moata/shared/src/deadline.ts';
import { respond } from '@moata/shared/src/respond.ts';
import { createKeys, messageOf } from '@moata/shared/src/synced.ts';

import type { Current as DutyCurrent, Duty } from '../shift/duty.ts';
import { createJudge } from './dropped.ts';

type Place = { pickup_zone_id: string; name: string; bay_id: string; bay_name: string; lat: number; lng: number };
export type Decision = 'ACCEPTED' | 'DECLINED';
export type Change = {
  proposal_id: string; version: number; attempt_no: number; reason: string; current: Place; pickup: Place; pickup_at: string; respond_by: string;
  decision: Decision | null; consent: { required_count: number; waiting_count: number };
};
export type End = 'CONFIRMED' | 'DECLINED' | 'CLOSED' | 'CANCELED' | 'CHECKING' | 'DROPPED_DECLINED' | 'DROPPED_SILENT';
type State = { shown: Change | null; end: End | null; reply: { decision: Decision; isUnsure: boolean } | null; notice: string };
type Links = { duty: Duty; request: Api['request']; now: () => number | null; newKey: () => string; wait: () => Promise<void> };
type Trip = { trip_id: string; proposal_id: string; status?: string; trip_status?: string };
export type ChangeStore = ReturnType<typeof createChange>;

const isCount = (value: unknown) => Number.isInteger(value) && (value as number) > 0;
const isSame = (a: Change | null, b: Change | null) => !!a && !!b && a.proposal_id === b.proposal_id && a.version === b.version && a.attempt_no === b.attempt_no;

export function changeOf(current: DutyCurrent | null): Change | null {
  const { pickup_change: change, trip } = (current ?? {}) as { pickup_change?: Change | null; trip?: Trip | null };
  if (!change || !trip || (trip.trip_status ?? trip.status) !== 'ASSIGNED') return null;
  const isWhole = !!change.proposal_id && isCount(change.version) && isCount(change.attempt_no) && !Number.isNaN(Date.parse(change.respond_by));
  return isWhole && change.current && change.pickup && change.consent ? change : null;
}

export const canAnswer = (change: Change, now: number | null) => change.decision === null && now !== null && now < Date.parse(change.respond_by);

export const consentText = ({ required_count: all, waiting_count: waiting }: Change['consent']) => (all ? `${all - waiting}/${all} 완료` : '필요 없음');

const RIEUL = 8;
export function withRo(name: string) {
  const code = name.charCodeAt(name.length - 1) - 0xac00;
  const final = code >= 0 && code < 11_172 ? code % 28 : 0;
  return `${name}${final && final !== RIEUL ? '으로' : '로'}`;
}

export const isDropped = (end: End | null) => end === 'DROPPED_DECLINED' || end === 'DROPPED_SILENT';

export function watchOf(current: DutyCurrent | null, end: End | null = null): Watch {
  const change = changeOf(current);
  return { every: change || end === 'CHECKING' ? 3000 : null, deadline: change?.respond_by ?? null };
}

function endOf(change: Change, trip: Trip | null, tripId: string | null): End {
  if (!trip || trip.trip_id !== tripId) return 'CANCELED';
  return trip.proposal_id === change.proposal_id ? 'CONFIRMED' : 'CLOSED';
}

export function createChange({ duty, request, now, newKey, wait }: Links) {
  const keyFor = createKeys(newKey);
  const listeners = new Set<() => void>();
  let state: State = { shown: null, end: null, reply: null, notice: '' };
  let tripId: string | null = null;
  let seen: Change | null = null;

  const set = (patch: Partial<State>) => {
    if (!duty.isOpen()) return;
    state = { ...state, ...patch };
    listeners.forEach((notify) => notify());
  };

  const judge = createJudge({ duty, request, now, wait, show: (end) => set({ end }) });

  function follow() {
    const { me, current } = duty.get();
    judge.follow(me);
    if (!current) return;
    const { shown, end } = state;
    const trip = current.trip as Trip | null;
    const change = changeOf(current);
    if (!change) {
      if (!shown) return;
      const next = endOf(shown, trip, tripId);
      const isElsewhere = next === 'CONFIRMED' || (!!trip && next === 'CANCELED');
      if (isElsewhere) judge.leave();
      else if (judge.isOpen()) return judge.suspect();
      if (!trip && isDropped(end)) return;
      const latest = end === 'DECLINED' && next === 'CLOSED' ? end : next;
      if (latest !== end) set({ end: latest });
    } else if (!isSame(shown, change)) {
      tripId = trip!.trip_id;
      judge.watch({ driverId: me?.driver_id, shiftId: me?.shift?.shift_id, tripId, change });
      set({ shown: change, end: null, reply: null, notice: '' });
    } else if (end === 'CHECKING') judge.reopen();
    else if (!end && change !== seen) set({ shown: { ...change, decision: change.decision ?? shown!.decision } });
    if (change?.decision) judge.saved(change.decision);
    seen = change;
  }
  duty.subscribe(follow);
  follow();

  return {
    judge,
    poll: () => (state.end === 'CHECKING' ? judge.suspect() : void duty.refresh()),
    get: () => state,
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
    async reply(decision: Decision, asked: Change) {
      const canSend = () => duty.isOpen() && !state.end && isSame(state.shown, asked) && canAnswer(state.shown!, now());
      if (state.reply || !canSend()) return;
      const { proposal_id, version, attempt_no } = asked;
      const path = `/driver/dispatch-proposals/${encodeURIComponent(proposal_id)}/responses`;
      const body = { version, attempt_no, decision, ...(decision === 'DECLINED' ? { decline_reason: 'UNAVAILABLE' } : {}) };
      const isShown = () => isSame(state.shown, asked);
      set({ reply: { decision, isUnsure: false }, notice: '' });
      judge.sending(decision);
      try {
        const sent = await respond({
          send: () => request('POST', path, { body, idempotencyKey: keyFor(path, body), canResend: canSend }).then(() => true),
          isOpen: async () => {
            if (!duty.isOpen()) return false;
            await duty.sync();
            return canSend();
          },
          onUnsure: () => {
            if (!isShown()) return;
            judge.unsure(decision);
            set({ reply: { decision, isUnsure: true } });
          },
          wait,
        });
        if (sent && isShown()) {
          judge.saved(decision);
          if (decision === 'DECLINED' && judge.isOpen()) return await judge.check();
          if (decision === 'ACCEPTED') set({ shown: { ...state.shown!, decision } });
        }
        await duty.load();
      } catch (e) {
        if (isShown()) judge.refused(decision, e);
        await duty.load();
        if (isShown() && !(e instanceof ApiError && e.code === 'NOT_RESENT')) set({ notice: messageOf(e) });
      } finally {
        if (isShown()) set({ reply: null });
      }
    },
  };
}
