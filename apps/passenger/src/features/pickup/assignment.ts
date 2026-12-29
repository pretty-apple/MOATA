import { ApiError, type Api } from '@moata/shared/src/api.ts';
import type { Watch } from '@moata/shared/src/deadline.ts';
import { createSequence, isStateEvent, type StreamEvent } from '@moata/shared/src/sequence.ts';
import { createSynced } from '@moata/shared/src/synced.ts';

import { decide, type CallDetail, type Current } from '../call-recovery/recovery.ts';

type Vehicle = { plate_number: string; model: string | null; color: string | null };
type Stop = { sequence: number; name: string; eta: string | null };
/** 호출의 배차 요약. 배정됐는지는 이것으로만 정한다. */
export type Summary = {
  call_id: string;
  call_status: string;
  dispatch_status: string;
  state_version: number;
  proposal: { proposal_id: string; status: string } | null;
  trip: { trip_id: string; status: string; pickup_at: string; entrance: string | null; driver: { name: string }; vehicle: Vehicle } | null;
};
/** 배정 상세. 하차지는 내 일행의 것만 온다. */
export type Detail = {
  call_id: string;
  call_status: string;
  state_version: number;
  trip_id: string;
  proposal_id: string;
  trip_status: string;
  is_pickup_blocked?: boolean; // 서버가 줄 때만 있다
  pickup: { pickup_zone_id: string; name: string; bay_id: string; bay_name: string; lat?: number; lng?: number };
  party_pin: string;
  pickup_at: string;
  leave_at?: string | null;
  driver_eta_seconds?: number | null;
  boarding_deadline_at: string | null;
  driver: { display_name: string; rating?: number | null };
  vehicle: Vehicle;
  stops: Stop[];
};
/** 화면에 보일 배정. 배정 상세가 아직 없는 서버에서는 `pickup`이 null이다. */
export type Assigned = {
  call_id: string;
  trip_id: string;
  proposal_id: string | null;
  pickup: Detail['pickup'] | null;
  party_pin: string | null;
  pickup_at: string;
  leave_at?: string | null;
  driver_eta_seconds?: number | null;
  driver_rating?: number | null;
  boarding_deadline_at: string | null;
  is_pickup_blocked: boolean;
  driver_name: string;
  vehicle: Vehicle;
  stops: Stop[];
};
/** CHECKING은 서로 어긋나 보류한 상태, NONE은 확정된 배정이 없는 상태, DENIED는 배정은 있으나 상세를 볼 수 없는 상태다. */
export type Stage = 'LOADING' | 'CHECKING' | 'NONE' | 'DENIED' | 'ASSIGNED' | 'RIDING';
type State = { stage: Stage; trip: Assigned | null; error: string };

const EVERY_MS: Record<Stage, number | null> = { LOADING: null, CHECKING: 5000, NONE: null, DENIED: 30_000, ASSIGNED: 10_000, RIDING: 30_000 };

/** 알림을 놓쳐도 취소와 재배정을 알 수 있게 다시 조회할 간격. */
export const watchOf = ({ stage, error }: Pick<State, 'stage' | 'error'>): Watch => ({ every: error && stage !== 'DENIED' ? 5000 : EVERY_MS[stage], deadline: null });

const isAt = (a: string, b: string) => Date.parse(a) === Date.parse(b);

/** 요약의 제안이 이 배정의 것이라고 볼 수 있을 때만 그 ID. */
const confirmedId = ({ proposal }: Summary) => (proposal?.status === 'CONFIRMED' ? proposal.proposal_id : undefined);

const isSame = (detail: Detail, { trip, ...call }: Summary & { trip: NonNullable<Summary['trip']> }) =>
  detail.call_id === call.call_id && detail.call_status === call.call_status && detail.state_version === call.state_version && detail.trip_id === trip.trip_id && detail.trip_status === trip.status
  && detail.vehicle.plate_number === trip.vehicle.plate_number && isAt(detail.pickup_at, trip.pickup_at) && [undefined, detail.proposal_id].includes(confirmedId({ trip, ...call }));

/** 호출 하나의 확정된 배정. 이벤트는 다시 조회할 계기로만 쓰고, 어긋난 것을 안 순간 이전 차량을 지운다. */
export function createAssignment({ request, callId }: { request: Api['request']; callId: string }) {
  const path = `/customer/calls/${encodeURIComponent(callId)}`;
  const sequence = createSequence();
  let notified: { version: number; trip_id: string; proposal_id?: string } | null = null; // 마지막 배정 알림. 확정의 근거가 아니라 조회 결과와 대조할 값이다

  let hasDetail = false; // 상세를 준 적이 있는 서버
  let wasAssigned = false; // 배정을 보인 적이 있다

  const isAsNotified = (version: number, tripId: string | undefined, proposalId?: string) =>
    notified?.version !== version || (notified.trip_id === tripId && (!proposalId || !notified.proposal_id || notified.proposal_id === proposalId));

  /**
   * 보이던 배정이 풀렸는지 current와 호출 상세로 확인한다. 이전 차량·연락은 확인하기 전에 지운다.
   * 둘이 요약과 같은 버전으로 맞아야 호출 화면으로 돌아간다.
   */
  async function isReleased(version: number, show: (stage: Stage) => void, isCurrent: () => boolean) {
    show('CHECKING');
    // 응답마다 도착하는 즉시 버전을 기억한다. 다른 쪽이 늦거나 실패해도 옛 배정을 다시 보이지 않는다
    const remember = (answer: { call_id: string; state_version: number } | undefined) => {
      if (isCurrent() && answer?.call_id === callId && Number.isInteger(answer.state_version)) sequence.read('CALL', callId, answer.state_version);
    };
    const [current, call] = await Promise.all([
      request<Current | null>('GET', '/customer/calls/current').then((found) => (remember(found?.call), found)),
      request<CallDetail>('GET', path).then((found) => (remember(found), found)),
    ]);
    const mine = current?.call?.call_id === callId ? current : null;
    if (call?.call_id !== callId) return false;
    if (call.state_version !== version || version < sequence.latest('CALL', callId) || mine?.trip) return false;
    const { stage } = decide(call, current);
    if (stage === 'ENDED') return !mine || (mine.call.status === call.status && mine.call.state_version === call.state_version);
    return ['SEARCHING', 'WAITING', 'PROPOSAL'].includes(stage) && !call.trip_id;
  }

  /** 요약과 상세가 같은 배정일 때만 돌려준다. 어긋나면 undefined다. */
  async function readOnce(isCurrent: () => boolean, show: (stage: Stage) => void): Promise<Omit<State, 'error'> | undefined> {
    const summary = await request<Summary>('GET', `${path}/dispatch`).catch((e) => {
      if (e instanceof ApiError && [403, 404].includes(e.status)) show('NONE');
      throw e;
    });
    const { call_id, call_status, dispatch_status, state_version, trip } = summary;
    const proposalId = confirmedId(summary);
    if (call_id !== callId || !Number.isInteger(state_version) || state_version < sequence.latest('CALL', callId) || !isAsNotified(state_version, trip?.trip_id, proposalId)) return undefined;
    if (isCurrent()) sequence.read('CALL', callId, state_version);
    if (dispatch_status !== 'ASSIGNED') {
      if (!wasAssigned) return { stage: 'NONE', trip: null };
      return (await isReleased(state_version, show, isCurrent)) ? { stage: 'NONE', trip: null } : undefined;
    }
    if (!trip || !['CONFIRMED', 'BOARDED'].includes(call_status) || !['ASSIGNED', 'IN_PROGRESS'].includes(trip.status)) return undefined;
    if (call_status === 'BOARDED' || trip.status === 'IN_PROGRESS') return { stage: 'RIDING', trip: null };
    const shown = store.get().trip;
    if (shown && (shown.trip_id !== trip.trip_id || shown.vehicle.plate_number !== trip.vehicle.plate_number || !isAt(shown.pickup_at, trip.pickup_at) || (proposalId && shown.proposal_id && shown.proposal_id !== proposalId))) show('CHECKING');
    const detail = await request<Detail>('GET', `${path}/assignment`).catch((e) => {
      if (e instanceof ApiError && e.status === 404) return e.code === 'NOT_FOUND' && !hasDetail ? null : undefined; // 경로가 아직 없는 서버와 배정이 없다는 답을 구별한다
      if (e instanceof ApiError && e.status === 403) show('DENIED'); // 요약은 배정됐다고 하므로 호출 화면으로 돌려보내면 서로 오간다
      throw e;
    });
    if (detail && isCurrent()) {
      hasDetail = true;
      if (detail.call_id === callId && Number.isInteger(detail.state_version)) sequence.read('CALL', callId, detail.state_version); // 상세가 더 새것이면 요약이 따라올 때까지 기다린다
    }
    if (detail === undefined || (detail && !isSame(detail, { ...summary, trip }))) return undefined;
    // 상세를 기다리는 동안 온 알림과도 맞아야 한다
    if (state_version < sequence.latest('CALL', callId) || !isAsNotified(state_version, trip.trip_id, detail ? detail.proposal_id : proposalId)) return undefined;
    const { vehicle, pickup_at } = trip;
    const base = { call_id, trip_id: trip.trip_id, vehicle, pickup_at };
    if (!detail) return { stage: 'ASSIGNED', trip: { ...base, proposal_id: proposalId ?? null, pickup: null, party_pin: null, boarding_deadline_at: null, is_pickup_blocked: false, driver_name: trip.driver.name, stops: [] } };
    const { proposal_id, pickup, party_pin, boarding_deadline_at, is_pickup_blocked, driver, stops, leave_at, driver_eta_seconds } = detail;
    return { stage: 'ASSIGNED', trip: { ...base, proposal_id, pickup, party_pin, boarding_deadline_at, is_pickup_blocked: !!is_pickup_blocked, driver_name: driver.display_name, driver_rating: driver.rating, leave_at, driver_eta_seconds, stops } };
  }

  async function read(isCurrent: () => boolean) {
    const show = (stage: Stage) => {
      if (isCurrent()) store.set({ stage, trip: null });
    };
    for (let left = 2; ; left--) {
      const found = await readOnce(isCurrent, show);
      if (found) return found;
      show('CHECKING');
      if (!left) throw new ApiError(0, 'UNSTABLE', '배차 상태를 확인하지 못했어요. 잠시 후 다시 확인할게요.');
    }
  }

  const store = createSynced({ stage: 'LOADING', trip: null, error: '' } as State, read, (found) => {
    wasAssigned ||= found.stage === 'ASSIGNED';
    store.set(found);
  });

  return {
    ...store,
    onEvent(event: StreamEvent) {
      if (event.type !== 'auth.ok' && !/^(dispatch|group|proposal|matching|call|boarding|pickup)\./.test(event.type)) return;
      if (!isStateEvent(event)) return void store.load();
      if (event.scope === 'CALL' && event.scope_id !== callId) return;
      const { trip } = store.get();
      const { trip_id, proposal_id } = event.data;
      const isMine = event.scope === 'CALL';
      const isLatest = event.state_version! >= sequence.latest('CALL', callId);
      const isNew = sequence.isNew(event);
      if (isMine && event.type === 'dispatch.assigned' && typeof trip_id === 'string' && isLatest) {
        notified = { version: event.state_version!, trip_id, proposal_id };
        if (trip && (trip.trip_id !== trip_id || (proposal_id && trip.proposal_id && trip.proposal_id !== proposal_id))) {
          store.set({ stage: 'CHECKING', trip: null });
          return void store.load();
        }
      }
      if (!isNew) return;
      if (isMine && event.type === 'dispatch.canceled' && trip && trip.trip_id === trip_id) store.set({ stage: 'CHECKING', trip: null });
      void store.load();
    },
  };
}
