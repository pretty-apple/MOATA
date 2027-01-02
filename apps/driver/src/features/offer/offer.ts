import { ApiError, type Api } from '@moata/shared/src/api.ts';
import type { Watch } from '@moata/shared/src/deadline.ts';
import { koreaTime } from '@moata/shared/src/format.ts';
import { respond } from '@moata/shared/src/respond.ts';
import { createSequence, isStateEvent, type StreamEvent } from '@moata/shared/src/sequence.ts';
import { createKeys, messageOf } from '@moata/shared/src/synced.ts';

import { isShiftId, type Current as DutyCurrent, type Duty, type Me } from '../shift/duty.ts';

import { pickupParties } from '../shift/controls.ts';
import type { Judge } from './dropped.ts';
import { canEnter, isDriverId, type Entry } from './entry.ts';

type Pickup = { pickup_zone_id: string; name: string; bay_id: string; bay_name: string; lat: number; lng: number };
export type Request = {
  proposal_id: string;
  version: number;
  attempt_no: number;
  respond_by: string;
  pickup: Pickup;
  pickup_at: string;
  entrance_name: string | null;
  passenger_count: number;
  dropoff_areas: (string | null)[];
  via_areas?: (string | null)[]; // 내리지 않고 들르는 곳
  estimated_income_krw: number | null;
  can_respond?: boolean; // 이 값과 통제 여부는 서버가 줄 때만 있다
  is_pickup_blocked?: boolean;
};
export type Trip = {
  state_version?: number;
  status?: string;
  trip_id: string;
  proposal_id: string;
  trip_status: string;
  pickup: Pickup;
  pickup_at: string;
  boarding_deadline_at: string | null;
  entrance_name: string | null;
  is_pickup_blocked?: boolean;
  parties: { call_id: string; call_status: string; passenger_count?: number; passengers: { participant_id: string; status: string }[] }[];
  stops: { sequence: number; kind: 'PICKUP' | 'DROPOFF'; name: string; eta: string | null; arrived_at: string | null; participant_ids: string[] }[];
};
/** 끝난 운행의 이력. 취소됐으면 승차 지점과 정차가 비어 온다. */
export type PastTrip = { trip_id: string; status: string; cancel_reason: string | null; canceled_at: string | null };
/** 근무가 조회한 현재 배차. 요청과 운행의 내용은 여기서만 읽는다. */
export type Current = Omit<DutyCurrent, 'pending_request' | 'trip'> & { pending_request: Request | null; trip: Trip | null };
export type Decision = 'ACCEPTED' | 'REJECTED';
type Accepted = Entry & { proposalId: string };
/** 버튼을 누른 화면에 보이던 요청과 기사·근무. */
export type Shown = Attempt & { driverId?: string; shiftId?: string };
type OfferState = { notice: string; reply: { decision: Decision; isUnsure: boolean; proposalId?: string } | null; entry: Accepted | null };
type Links = { duty: Duty; request: Api['request']; now: () => number | null; newKey: () => string; wait: () => Promise<void>; judge?: Judge };
export type Offer = ReturnType<typeof createOffer>;

type Attempt = Pick<Request, 'proposal_id' | 'version' | 'attempt_no'>;
const isSame = (a: Attempt | null | undefined, b: Attempt) => !!a && a.proposal_id === b.proposal_id && a.version === b.version && a.attempt_no === b.attempt_no;

const isCount = (value: unknown) => Number.isInteger(value) && (value as number) > 0;
const isAttempt = ({ proposal_id, version, attempt_no }: Partial<Attempt>) => typeof proposal_id === 'string' && proposal_id !== '' && isCount(version) && isCount(attempt_no);

/** 화면에 띄우고 답할 수 있게 온전히 온 요청. 빠진 것이 있으면 null이고, 다시 조회해 온전해지기를 기다린다. */
export function requestOf(current: Current | null): Request | null {
  const request = current?.pending_request;
  return request && isAttempt(request) && !Number.isNaN(Date.parse(request.respond_by)) && request.pickup && Array.isArray(request.dropoff_areas) ? request : null;
}

export const isRiding = ({ duty_status, trip }: Current) => duty_status === 'ON_TRIP' || trip?.trip_status === 'IN_PROGRESS';

/** 승차 확인을 열 수 있는 일행. 배정이 취소됐거나 일행이 빠졌거나 이미 출발했으면 null이다. */
export const partyOf = (current: Current, tripId: string, callId: string) =>
  (current.trip?.trip_id === tripId && !isRiding(current) && current.trip.parties.find((party) => party.call_id === callId)) || null;

/** 단독 호출은 대표 한 명만 명단에 있어 서버가 센 인원을 쓴다. */
export const countOf = (party: Trip['parties'][number]) => party.passenger_count ?? party.passengers.length;

export function currentOf(duty: Duty): Current | null {
  const current = duty.get().current as Current | null;
  const trip = current?.trip;
  if (!current || !trip || trip.parties) return current;
  // D5는 승차 정차지의 승객을 호출별로 묶어서 보여 준다.
  const stops = trip.stops ?? [];
  return { ...current, trip: { ...trip, trip_status: trip.status ?? trip.trip_status,
    parties: pickupParties(stops).map(group => ({ ...group, call_status: '' })),
    stops: stops.map(stop => ({ ...stop, eta: stop.eta ?? (stop as { arrive_at?: string }).arrive_at ?? null })),
  } };
}

/** 15초짜리 요청의 닫힘이나 승차 지점의 막힘·해제를 놓쳐도 응답할 시간이 남게 근무보다 자주 확인한다. */
export const watchOf = (current: Current | null): Watch => ({ every: current?.pending_request ? 3000 : null, deadline: requestOf(current)?.respond_by ?? null });

const TOO_LATE = '응답 시간이 지났어요.';
const CLOSED: Record<string, string> = {
  TIMEOUT: TOO_LATE, DECLINED: '', CALL_CANCELED: '승객이 호출을 취소했어요.', RECHECK_FAILED: '배차 조건이 바뀌어 요청이 끝났어요.', SHIFT_ENDED: '영업을 마쳐 요청이 끝났어요.',
};
/** 이 회차가 끝났다는 서버의 답. 여기 없는 거부는 아직 열려 있을 수 있다. */
const ENDED = ['PROPOSAL_CLOSED', 'PROPOSAL_ALREADY_CLOSED', 'PROPOSAL_EXPIRED', 'PROPOSAL_NOT_FOUND', 'PROPOSAL_VERSION_CONFLICT', 'STALE_VERSION', 'STALE_ATTEMPT', 'ATTEMPT_EXPIRED', 'RECHECK_FAILED', 'DECISION_CONFLICT', 'NOT_REQUESTED_DRIVER'];
const CANCELED: Record<string, string> = { DRIVER_CANCELED: '기사님이 취소했어요.', ALL_PARTIES_CANCELED: '승객이 모두 취소했어요.', VEHICLE_BREAKDOWN: '차량 고장으로 취소됐어요.' };
const ENDED_TRIP = '배정이 취소됐어요.';
const DROPPED = { DROPPED_DECLINED: '승차장 변경을 거절해 배차에서 빠졌어요', DROPPED_SILENT: '승차장 변경에 답하지 않아 배차에서 빠졌어요' };

function canceledText(past: PastTrip | null) {
  if (past?.status !== 'CANCELED') return '';
  const at = past.canceled_at ? `${koreaTime(past.canceled_at)}에 ` : '';
  return [`${at}${ENDED_TRIP}`, CANCELED[past.cancel_reason ?? '']].filter(Boolean).join(' ');
}

export const canReply = ({ me, current, reply }: { me: Me | null; current: Current | null } & Pick<OfferState, 'reply'>, now: number | null) => {
  const request = requestOf(current);
  // 누구의 어느 근무인지 확인하지 못한 답은 보내지 않는다.
  return !reply && now !== null && isDriverId(me?.driver_id) && isShiftId(me?.shift?.shift_id) && current?.duty_status === 'ONLINE' && !current.trip && !!request
    && request.can_respond !== false && !request.is_pickup_blocked && now < Date.parse(request.respond_by);
};

/** 기사 응답의 본문. 제안 ID는 경로에만 싣고, 거절은 서버의 값으로 바꾼다. */
const bodyOf = ({ version, attempt_no }: Request, decision: Decision, reason?: string) =>
  ({ version, attempt_no, ...(decision === 'REJECTED' ? { decision: 'DECLINED', decline_reason: reason } : { decision }) });

/** 지금 받은 배정 요청에 대한 응답과 그 결과. 요청과 운행은 근무의 조회 결과를 쓰고, 이벤트는 다시 조회할 계기로만 쓴다. */
export function createOffer({ duty, request, now, newKey, wait, judge }: Links) {
  const sequence = createSequence();
  const keyFor = createKeys(newKey);
  const listeners = new Set<() => void>();
  let state: OfferState = { notice: '', reply: null, entry: null };
  let taken: Accepted | null = null; // 이미 운행 화면으로 보낸 수락
  let accepting: Attempt | null = null; // 마지막으로 수락한 회차
  let isReplaced = false; // 그 뒤에 다른 요청을 봤다. 자동으로 이동하지 않는다
  let before = currentOf(duty);
  let gone: string | null = null;
  let ended: Attempt | null = null; // 마지막으로 답이 저장됐거나 닫힌 회차. 늦은 조회에 아직 열려 있어도 다시 띄우지 않는다

  const get = () => state;
  const set = (patch: Partial<OfferState>) => {
    if (!duty.isOpen()) return;
    state = { ...state, ...patch };
    listeners.forEach((notify) => notify());
  };
  const view = () => ({ me: duty.get().me, current: currentOf(duty), reply: state.reply });
  const shiftOf = () => duty.get().me?.shift?.shift_id;

  function close(attempt: Attempt, notice: string) {
    const current = currentOf(duty);
    if (!current || !isSame(current.pending_request, attempt)) return;
    duty.set({ current: { ...current, pending_request: null } });
    set({ notice });
  }

  function tell(notice: string) {
    const current = currentOf(duty);
    if (notice !== state.notice && !current?.trip && !current?.pending_request) set({ notice });
  }

  function tellJudged() {
    const judged = judge?.get();
    if (!judged || judged.tripId !== gone) return false;
    tell(judged.end in DROPPED ? DROPPED[judged.end as keyof typeof DROPPED] : judged.isVague ? ENDED_TRIP : canceledText(judged.past));
    return true;
  }
  judge?.subscribe(() => {
    const judged = judge.get();
    if (judged && judged.end !== 'CHECKING') gone = judged.tripId;
    tellJudged();
  });

  /** 없어진 운행이 취소된 것이면 이력에서 이유와 시각만 알린다. 근무 상태는 근무 조회로만 정한다. */
  async function explain(tripId: string) {
    gone = tripId;
    if (tellJudged()) return;
    const past = await request<PastTrip>('GET', `/driver/trips/${encodeURIComponent(tripId)}`).catch(() => null);
    const notice = past?.trip_id === tripId ? canceledText(past) : '';
    if (notice && gone === tripId) tell(notice);
  }

  duty.subscribe(() => {
    const [last, current] = [before, currentOf(duty)];
    if (accepting && current?.pending_request && !isSame(current.pending_request, accepting)) isReplaced = true;
    if (current && ended && isSame(current.pending_request, ended)) return duty.set({ current: { ...current, pending_request: null } });
    before = current;
    if (!current || last === current) return;
    const { pending_request: asked, trip } = current;
    if (trip ? trip.trip_id !== last?.trip?.trip_id : asked && !isSame(last?.pending_request, asked)) {
      gone = null;
      set({ notice: '' });
    }
    else if (last?.pending_request && !asked && !trip && !state.reply && !state.notice && (now() ?? 0) >= Date.parse(last.pending_request.respond_by)) set({ notice: TOO_LATE });
    if (last?.trip && !trip) void explain(last.trip.trip_id);
  });

  return {
    get,
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
    /** 수락을 확인하는 중이거나 운행 화면으로 가는 중이다. 이때 홈으로 보내면 이동이 서로 겹친다. */
    isEntering: (proposalId: string) => !!proposalId &&
      ((state.reply?.decision === 'ACCEPTED' && state.reply.proposalId === proposalId) || state.entry?.proposalId === proposalId),
    /** 확정을 확인한 수락의 운행 ID를 한 번만 내준다. 이동 직전의 조회 결과와 다시 대조한다. */
    takeEntry(proposalId: string) {
      const { entry } = state;
      if (!entry || entry.proposalId !== proposalId || entry === taken) return null;
      if (isReplaced || !canEnter(duty, entry)) {
        set({ entry: null });
        return null;
      }
      taken = entry;
      return entry.tripId;
    },
    async reply(decision: Decision, reason?: string, shown?: Shown) {
      const asked = currentOf(duty)?.pending_request;
      if (!asked || !canReply(view(), now())) return;
      // 화면이 다시 그려지기 전에 눌린 버튼은 지금 요청에 답하지 않는다.
      if (shown && !(isSame(asked, shown) && duty.get().me?.driver_id === shown.driverId && shiftOf() === shown.shiftId)) return;
      const { proposal_id } = asked;
      const shiftId = shiftOf();
      const driverId = duty.get().me?.driver_id;
      let entry: Accepted | null = null;
      const path = `/driver/dispatch-proposals/${encodeURIComponent(proposal_id)}/responses`;
      const body = bodyOf(asked, decision, reason);
      const canSend = () => duty.isOpen() && duty.get().me?.driver_id === driverId && shiftOf() === shiftId && isSame(currentOf(duty)?.pending_request, asked) && canReply({ ...view(), reply: null }, now());
      const isStillOpen = () => isSame(currentOf(duty)?.pending_request, asked) && (now() ?? 0) < Date.parse(asked.respond_by); // 막혀 있어도 풀리면 다시 답할 수 있다
      accepting = decision === 'ACCEPTED' ? asked : null;
      isReplaced = false;
      set({ reply: { decision, isUnsure: false, proposalId: proposal_id }, notice: '', entry: null });
      try {
        type Saved = { trip_id?: string | null; proposal_id?: string; decision?: string; result?: string } | null | undefined;
        // 성공 응답은 감싸 둔다. `sent`가 null이면 응답을 잃은 것이고, 본문이 빈 성공과는 다르다.
        const sent = await respond({
          send: () => request<Saved>('POST', path, { body, idempotencyKey: keyFor(path, body), canResend: canSend }).then((data) => ({ data })),
          isOpen: async () => {
            if (!duty.isOpen()) return false;
            await duty.sync();
            return canSend();
          },
          onUnsure: () => set({ reply: { decision, isUnsure: true, proposalId: proposal_id } }),
          wait,
        });
        const saved = sent?.data;
        if (saved) ended = asked; // 저장을 확인하지 못했으면 아직 열려 있을 수 있다
        close(asked, '');
        await duty.load();
        await duty.settled();
        const trip = currentOf(duty)?.trip;
        const isMine = !!trip && (saved?.trip_id ? trip.trip_id === saved.trip_id && (!trip.proposal_id || trip.proposal_id === proposal_id) : trip.proposal_id === proposal_id);
        if (decision === 'ACCEPTED' && !duty.get().error && !state.notice && !isMine && !isStillOpen())
          set({ notice: trip ? '수락한 배정이 바뀌었어요. 지금 보이는 운행을 확인해 주세요.' : '배정이 확정되지 않았어요. 다음 요청을 기다려 주세요.' });
        // 응답을 잃었으면 D5의 제안으로만 확인한다. 온 응답은 내 제안의 확정과 운행 ID가 있어야 한다.
        const isConfirmed = !sent || (saved?.proposal_id === proposal_id && saved.decision === 'ACCEPTED' && saved.result === 'CONFIRMED');
        const tripId = sent ? saved?.trip_id : trip?.trip_id;
        const target = driverId && shiftId && tripId ? { driverId, shiftId, tripId, proposalId: proposal_id } : null;
        if (decision === 'ACCEPTED' && isConfirmed && !isReplaced && !state.notice && target && canEnter(duty, target)) entry = target;
      } catch (e) {
        if (e instanceof ApiError && e.status === 400) return set({ notice: messageOf(e) });
        const code = e instanceof ApiError ? e.code : '';
        if (ENDED.includes(code)) {
          ended = asked;
          close(asked, '');
        }
        await duty.load();
        if (code !== 'NOT_RESENT' || !isStillOpen()) set({ notice: messageOf(e) });
      } finally {
        set({ reply: null, entry });
      }
    },
    /** 근무도 같은 이벤트로 다시 조회한다. 여기서는 끝난 요청과 취소된 운행을 조회 전에 치우기만 한다. */
    onEvent(event: StreamEvent) {
      const shiftId = shiftOf();
      const current = currentOf(duty);
      if (!shiftId || !isStateEvent(event) || event.scope !== 'SHIFT' || event.scope_id !== shiftId || !current) return;
      if (event.type === 'dispatch.request_closed' && !isAttempt(event.data)) return; // 어느 회차인지 모르면 근무의 조회에 맡긴다
      if (current.state_version !== null) sequence.read('SHIFT', shiftId, current.state_version);
      if (!sequence.isNew(event)) return;
      if (event.type === 'dispatch.request_closed') {
        const { proposal_id, version, attempt_no } = event.data;
        ended = { proposal_id, version, attempt_no };
        close(ended, CLOSED[event.data.reason] ?? '요청이 끝났어요.');
      }
      if (event.type === 'dispatch.canceled' && current.trip && current.trip.trip_id === event.data.trip_id) {
        duty.set({ current: null }); // 이어서 영업 중인지는 다시 조회해야 안다
        set({ notice: ENDED_TRIP });
        void explain(event.data.trip_id);
      }
    },
  };
}
