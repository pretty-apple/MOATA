import { ApiError, type Api } from '@moata/shared/src/api.ts';
import { isStateEvent, type StreamEvent } from '@moata/shared/src/sequence.ts';

import { hasSentCancel } from '../shift/controls.ts';
import type { Duty, Me } from '../shift/duty.ts';
import type { Change, Decision, End } from './change.ts';
import type { PastTrip } from './offer.ts';

const KEPT_AFTER_MS = 30_000;
const NOT_SAVED = ['PROPOSAL_EXPIRED', 'PROPOSAL_ALREADY_CLOSED'];

type Answers = Partial<Record<Decision, 'SENDING' | 'UNSURE' | 'SAVED'>>;
type Target = { driverId?: string; shiftId?: string; tripId: string; change: Change };
type Facts = { past: PastTrip | null; respondBy: string; reason: string; answers: Answers; isMine: boolean };
type Verdict = { end: 'DROPPED_DECLINED' | 'DROPPED_SILENT' | 'CANCELED'; isVague: boolean };
type Links = { duty: Duty; request: Api['request']; now: () => number | null; wait: () => Promise<void>; show: (end: End | null) => void };
export type Judge = ReturnType<typeof createJudge>;

const DECLINED: Verdict = { end: 'DROPPED_DECLINED', isVague: false };
const SILENT: Verdict = { end: 'DROPPED_SILENT', isVague: false };
const KNOWN: Verdict = { end: 'CANCELED', isVague: false };
const VAGUE: Verdict = { end: 'CANCELED', isVague: true };

export function verdictOf({ past, respondBy, reason, answers, isMine }: Facts): Verdict {
  if (!past) return VAGUE;
  if (past.status !== 'CANCELED' || past.cancel_reason !== 'DRIVER_CANCELED' || (reason && reason !== 'NO_DRIVER') || isMine) return KNOWN;
  const [canceledAt, deadline] = [Date.parse(past.canceled_at ?? ''), Date.parse(respondBy)];
  if (answers.DECLINED) return answers.DECLINED === 'SAVED' || canceledAt < deadline ? DECLINED : VAGUE;
  if (reason) return SILENT;
  return !answers.ACCEPTED && canceledAt >= deadline ? SILENT : VAGUE;
}

export function createJudge({ duty, request, now, wait, show }: Links) {
  const listeners = new Set<() => void>();
  let target: Target | null = null;
  let answers: Answers = {};
  let reason = '';
  let past: PastTrip | null = null;
  let verdict: Verdict | null = null;
  let isChecking = false;
  let isRunning = false;
  let turn = 0;

  const tell = (end: End | null) => {
    show(end);
    listeners.forEach((notify) => notify());
  };
  const isKept = () => answers.DECLINED === 'SAVED' || !!reason;

  function leave(end?: End) {
    target = null;
    isChecking = false;
    isRunning = false;
    turn++;
    if (end) tell(end);
  }

  function decide() {
    isChecking = false;
    verdict = verdictOf({ past, respondBy: target!.change.respond_by, reason, answers, isMine: hasSentCancel(duty, target!.tripId) });
    tell(verdict.end);
  }

  async function check() {
    const [mine, asked] = [++turn, target];
    const isCurrent = () => duty.isOpen() && mine === turn && asked !== null && asked === target;
    if (!isCurrent()) return;
    if (!isChecking) {
      isChecking = true;
      tell('CHECKING');
    }
    isRunning = true;
    try {
      await null;
      while (isCurrent()) {
        const time = now();
        const canKeep = isKept() || (time !== null && time >= Date.parse(asked!.change.respond_by) + KEPT_AFTER_MS);
        const data = await duty.sync().catch((e: unknown) => (e instanceof ApiError && e.code === 'SUPERSEDED' ? 'SUPERSEDED' as const : null));
        if (data === 'SUPERSEDED') {
          await wait();
          continue;
        }
        if (!data || !isCurrent()) return;
        if (data.me.driver_id !== asked!.driverId) return leave('CANCELED');
        if (data.current.trip) {
          if (canKeep && isChecking) leave(answers.DECLINED === 'SAVED' ? 'DECLINED' : 'CLOSED');
          return;
        }
        const read = await request<PastTrip>('GET', `/driver/trips/${encodeURIComponent(asked!.tripId)}`).catch(() => null);
        if (!isCurrent()) return;
        past = read?.trip_id === asked!.tripId ? read : null;
        return decide();
      }
    } finally {
      if (mine === turn) isRunning = false;
    }
  }

  return {
    check,
    leave,
    isOpen: () => target !== null && verdict === null,
    subscribe: (notify: () => void) => void listeners.add(notify),
    watch(next: Target) {
      leave();
      [target, answers, reason, past, verdict] = [next, {}, '', null, null];
    },
    follow(me: Me | null) {
      if (target && me?.shift && me.shift.shift_id !== target.shiftId) leave(isChecking || verdict ? 'CANCELED' : undefined);
    },
    suspect: () => void (isRunning || check()),
    reopen() {
      if (!isChecking || isKept()) return;
      isChecking = false;
      tell(null);
    },
    sending: (decision: Decision) => void (answers[decision] ??= 'SENDING'),
    unsure: (decision: Decision) => void (answers[decision] = 'UNSURE'),
    saved: (decision: Decision) => void (answers[decision] = 'SAVED'),
    refused(decision: Decision, e: unknown) {
      if (answers[decision] === 'SENDING' || (e instanceof ApiError && NOT_SAVED.includes(e.code))) delete answers[decision];
    },
    get: () => (target && (isChecking || verdict) ? { tripId: target.tripId, past, ...(verdict ?? { end: 'CHECKING' as const, isVague: true }) } : null),
    onEvent(event: StreamEvent) {
      if (!target || !isStateEvent(event) || event.scope !== 'SHIFT' || event.scope_id !== target.shiftId || event.data.trip_id !== target.tripId) return;
      const { proposal_id, version, status, close_reason } = event.data;
      if (event.type === 'pickup.change_proposed') {
        if (proposal_id !== target.change.proposal_id || version !== target.change.version || status !== 'CLOSED' || typeof close_reason !== 'string') return;
        reason = close_reason;
      } else if (event.type !== 'dispatch.canceled') return;
      if (!verdict) void check();
      else if (past) decide();
    },
  };
}
