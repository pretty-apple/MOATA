import { ApiError, type Api } from '@moata/shared/src/api.ts';
import type { Watch } from '@moata/shared/src/deadline.ts';
import { createSequence, isStateEvent, type StreamEvent } from '@moata/shared/src/sequence.ts';
import { createSynced } from '@moata/shared/src/synced.ts';

import { decide, type CallDetail, type Current } from '../call-recovery/recovery.ts';
import { afterRematch } from './rematch-return.ts';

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
  state_version: number; // 이 배정을 확인한 호출 버전. 선택지 응답의 버전과 대조한다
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
/** CHECKING은 서로 어긋나 보류한 상태, NONE은 배정이 없음을 세 조회로 확인한 상태, DENIED는 요약이나 상세를 볼 수 없어 배정이 있는지 모르거나 보일 수 없는 상태다. */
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

/** 재탐색을 접수했거나 결과를 모르는 운행과 그때의 호출 버전. */
type Left = { tripId: string; version: number };
type Links = { request: Api['request']; callId: string; leftOf?: () => Left | null };

/**
 * 호출 하나의 확정된 배정. 이벤트는 다시 조회할 계기로만 쓰고, 어긋난 것을 안 순간 이전 차량을 지운다.
 * leftOf가 가리키는 운행은 서버가 아직 배정됐다고 답해도 보이지 않는다.
 */
export function createAssignment({ request, callId, leftOf = () => null }: Links) {
  const path = `/customer/calls/${encodeURIComponent(callId)}`;
  const sequence = createSequence();
  let notified: { version: number; trip_id: string; proposal_id?: string } | null = null; // 마지막 배정 알림. 확정의 근거가 아니라 조회 결과와 대조할 값이다

  let hasDetail = false; // 상세를 준 적이 있는 서버
  let isReturned = false; // 배정이 없음을 세 조회로 확인해 호출 화면으로 보냈다

  const isAsNotified = (version: number, tripId: string | undefined, proposalId?: string) =>
    notified?.version !== version || (notified.trip_id === tripId && (!proposalId || !notified.proposal_id || notified.proposal_id === proposalId));

  /** 요약과 대조할 current와 호출 상세. 상세가 요약과 같은 호출의 같은 버전이고 더 늦은 버전을 본 적이 없을 때만 돌려준다. */
  async function readPair(version: number, isCurrent: () => boolean) {
    // 응답마다 도착하는 즉시 버전을 기억한다. 다른 쪽이 늦거나 실패해도 옛 배정을 다시 보이지 않는다
    const remember = (answer: { call_id: string; state_version: number } | undefined) => {
      if (isCurrent() && answer?.call_id === callId && Number.isInteger(answer.state_version)) sequence.read('CALL', callId, answer.state_version);
    };
    const [current, call] = await Promise.all([
      request<Current | null>('GET', '/customer/calls/current').then((found) => (remember(found?.call), found)),
      request<CallDetail>('GET', path).then((found) => (remember(found), found)),
    ]);
    const isMatched = call?.call_id === callId && call.state_version === version && version >= sequence.latest('CALL', callId);
    return isMatched ? { current, call } : null;
  }

  /**
   * 배정이 없는지 current와 호출 상세로 확인한다. 앱을 다시 켠 첫 조회도 확인한다. 이전 차량·연락은 확인하기 전에 지운다.
   * 둘이 요약과 같은 버전으로 맞아야 호출 화면으로 돌아간다.
   */
  async function isReleased(version: number, show: (stage: Stage) => void, isCurrent: () => boolean) {
    show('CHECKING');
    const pair = await readPair(version, isCurrent);
    if (!pair) return false;
    const { current, call } = pair;
    const mine = current?.call?.call_id === callId ? current : null;
    if (mine?.trip) return false;
    const { stage } = decide(call, current);
    if (stage === 'ENDED') return !mine || (mine.call.status === call.status && mine.call.state_version === call.state_version);
    const left = leftOf();
    if (left && version <= left.version) return false; // 재탐색이 저장되면 버전이 오른다
    return ['SEARCHING', 'WAITING', 'PROPOSAL'].includes(stage) && !call.trip_id;
  }

  /** 재탐색 뒤의 새 배정인지. current와 호출 상세도 같은 새 운행을 승차 전이라고 해야 한다. */
  async function isReassigned(version: number, tripId: string, left: Left, isCurrent: () => boolean) {
    const pair = await readPair(version, isCurrent);
    const view = pair && afterRematch(pair.call, pair.current, left.tripId);
    return view?.stage === 'PICKUP' && view.tripId === tripId;
  }

  /** 요약과 상세가 같은 배정일 때만 돌려준다. 어긋나면 undefined다. */
  async function readOnce(isCurrent: () => boolean, show: (stage: Stage) => void): Promise<Omit<State, 'error'> | undefined> {
    const summary = await request<Summary>('GET', `${path}/dispatch`).catch((e) => {
      // 요약이 거부된 것은 배정이 없다는 확인이 아니다. 배정만 지우고 머문다. 이미 돌아갔으면 두 번 보내지 않게 그대로 둔다
      if (e instanceof ApiError && [403, 404].includes(e.status) && isCurrent() && store.get().stage !== 'NONE') {
        isReturned = false; // 다음에 돌아가려면 세 조회로 다시 확인한다
        show('DENIED');
      }
      throw e;
    });
    const { call_id, call_status, dispatch_status, state_version, trip } = summary;
    const proposalId = confirmedId(summary);
    if (call_id !== callId || !Number.isInteger(state_version) || state_version < sequence.latest('CALL', callId) || !isAsNotified(state_version, trip?.trip_id, proposalId)) return undefined;
    if (isCurrent()) sequence.read('CALL', callId, state_version);
    if (dispatch_status !== 'ASSIGNED') {
      return isReturned || (await isReleased(state_version, show, isCurrent)) ? { stage: 'NONE', trip: null } : undefined;
    }
    if (!trip || !['CONFIRMED', 'BOARDED'].includes(call_status) || !['ASSIGNED', 'IN_PROGRESS'].includes(trip.status)) return undefined;
    /** 재탐색을 보낸 운행이거나 그때보다 새롭지 않은 답인지. */
    const isLeft = () => {
      const left = leftOf();
      return !!left && (trip.trip_id === left.tripId || state_version <= left.version);
    };
    if (isLeft()) return undefined;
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
    const left = leftOf();
    if (left && store.get().trip?.trip_id !== trip.trip_id && !(await isReassigned(state_version, trip.trip_id, left, isCurrent))) return undefined;
    // 상세를 기다리는 동안 온 알림과도 맞아야 한다. 그사이 이 운행에서 재탐색을 보냈을 수도 있다
    if (isLeft() || state_version < sequence.latest('CALL', callId) || !isAsNotified(state_version, trip.trip_id, detail ? detail.proposal_id : proposalId)) return undefined;
    const { vehicle, pickup_at } = trip;
    const base = { call_id, state_version, trip_id: trip.trip_id, vehicle, pickup_at };
    if (!detail) return { stage: 'ASSIGNED', trip: { ...base, proposal_id: proposalId ?? null, pickup: null, party_pin: null, boarding_deadline_at: null, is_pickup_blocked: false, driver_name: trip.driver.name, stops: [] } };
    const { proposal_id, pickup, party_pin, boarding_deadline_at, is_pickup_blocked, driver, stops, leave_at, driver_eta_seconds } = detail;
    return { stage: 'ASSIGNED', trip: { ...base, proposal_id, pickup, party_pin, boarding_deadline_at, is_pickup_blocked: !!is_pickup_blocked, driver_name: driver.display_name, driver_rating: driver.rating, leave_at, driver_eta_seconds, stops } };
  }

  async function read(isCurrent: () => boolean) {
    const show = (stage: Stage) => {
      if (isCurrent()) store.set({ stage, trip: null });
    };
    // 조회가 실패해도 이전 차량이 남지 않게 첫 요청을 보내기 전에 지운다
    const shown = store.get().trip;
    if (shown && shown.trip_id === leftOf()?.tripId) show('CHECKING');
    for (let retries = 2; ; retries--) {
      const found = await readOnce(isCurrent, show);
      if (found) return found;
      show('CHECKING');
      if (!retries) throw new ApiError(0, 'UNSTABLE', '배차 상태를 확인하지 못했어요. 잠시 후 다시 확인할게요.');
    }
  }

  const store = createSynced({ stage: 'LOADING', trip: null, error: '' } as State, read, (found) => {
    // 배정이 없음을 확인했으면 기억한다. 뒤이은 조회가 다시 CHECKING을 거쳐 호출 화면으로 두 번 보내지 않는다
    isReturned = found.stage === 'NONE';
    store.set(found);
  });

  return {
    ...store,
    /** 조회와 알림에서 본 이 호출의 가장 높은 버전. 새로 조회하지 않는다. */
    latestVersion: () => sequence.latest('CALL', callId),
    onEvent(event: StreamEvent) {
      const { stage, error } = store.get();
      if (stage === 'NONE' && !error) return; // 이미 호출 화면으로 보냈다. 그 뒤의 소식은 호출 화면이 받는다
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
