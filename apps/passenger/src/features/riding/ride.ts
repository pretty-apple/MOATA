import { ApiError, type Api } from '@moata/shared/src/api.ts';
import type { Watch } from '@moata/shared/src/deadline.ts';
import { koreaTime } from '@moata/shared/src/format.ts';
import { createSequence, isStateEvent, type StreamEvent } from '@moata/shared/src/sequence.ts';
import { createSynced } from '@moata/shared/src/synced.ts';

import type { TripReceipt } from '../pay/api.ts';
import { getPayState } from '../pay/fare.ts';

export type Me = { call_id: string; trip_id: string; participant_id: string };
export type Vehicle = { plate_number: string; model: string | null; taxi_type: string | null; color: string | null };
export type Passenger = { participant_id: string; display_name: string; seat: string | null; status: 'WAITING' | 'BOARDED' | 'NO_SHOW' | 'ALIGHTED'; arrived_at: string | null };
export type Stop = { sequence: number; name: string; eta: string | null };
export type Pickup = { name: string; bay_name: string; entrance_name: string | null };
export type Ride = {
  me: Me; hasDeparted: boolean; isBoarded: boolean; isPinChecked: boolean; vehicle: Vehicle; passengers: Passenger[]; stops: Stop[]; pickup: Pickup; pin: string;
};
export type Over = 'ALIGHTED' | 'NO_SHOW' | 'COMPLETED' | 'INTERRUPTED' | 'CANCELED';
export type View =
  | { stage: 'LOADING' | 'CHECKING' | 'PICKUP' | 'CALL' }
  | { stage: 'BOARDING' | 'RIDING'; ride: Ride }
  | { stage: 'OVER'; over: Over; tripId: string | null; shareId: string | null; fare?: 'READY' | 'HELD'; isPartyRiding?: boolean };
type State = { view: View; me: Me | null; error: string };

type Current = {
  call: { call_id: string; status: string; state_version: number };
  trip: { trip_id: string; status: string } | null;
  my_ride: { participant_id: string; status: string } | null;
};
type Dispatch = { call_id: string; call_status: string; dispatch_status: string; trip: { trip_id: string } | null };
type Trip = { trip_id: string; trip_status: string; boarded_at: string | null; alighted_at: string | null; share_id: string | null };
type Boarding = { trip_id: string; is_pin_checked: boolean; passengers: Passenger[] };
type Assignment = { trip_id: string; stops: Stop[]; pickup: Pickup; party_pin: string };

const EVERY_MS = 15_000;
const RETRIES = 2;
const SEATS: Record<string, string> = { FRONT: '앞좌석', REAR_LEFT: '뒷좌석 왼쪽', REAR_CENTER: '뒷좌석 가운데', REAR_RIGHT: '뒷좌석 오른쪽' };

const snapshot = ({ call, trip, my_ride }: Current) => JSON.stringify([call.call_id, call.status, call.state_version, trip?.trip_id, trip?.status, my_ride?.participant_id, my_ride?.status]);

export const isSameMe = (a: Me | null, b: Me | null) => !!a && !!b && a.call_id === b.call_id && a.trip_id === b.trip_id && a.participant_id === b.participant_id;

function overOf({ trip_status, boarded_at, alighted_at }: Trip, callStatus: string): Over | null {
  if (callStatus === 'NO_SHOW') return 'NO_SHOW';
  if (trip_status === 'CANCELED') return 'CANCELED';
  if (trip_status !== 'IN_PROGRESS' && trip_status !== 'COMPLETED' && trip_status !== 'INTERRUPTED') return null;
  if (!boarded_at) return 'NO_SHOW';
  if (trip_status !== 'IN_PROGRESS') return trip_status;
  return alighted_at ? 'ALIGHTED' : null;
}

export function createRide({ request, callId }: { request: Api['request']; callId: string }) {
  const path = `/customer/calls/${encodeURIComponent(callId)}`;
  const sequence = createSequence();
  const readCurrent = () => request<Current | null>('GET', '/customer/calls/current');
  const readTrip = (tripId: string) => request<Trip>('GET', `/customer/trips/${encodeURIComponent(tripId)}`);

  async function withFare(view: Extract<View, { stage: 'OVER' }>): Promise<View> {
    if (!isWaitingFare(view) || !view.tripId || !view.shareId) return view;
    const receipt = await request<TripReceipt>('GET', `/customer/trips/${encodeURIComponent(view.tripId)}/receipt`).catch(() => null);
    return receipt ? { ...view, fare: getPayState(receipt) === 'HELD' ? 'HELD' : 'READY' } : view;
  }

  async function readEnd(isSameCall: boolean): Promise<View | null> {
    const { call_id, call_status, dispatch_status, trip } = await request<Dispatch>('GET', `${path}/dispatch`);
    if (call_id !== callId) return null;
    if (dispatch_status !== 'ENDED' && dispatch_status !== 'ASSIGNED') return { stage: 'CALL' };
    if (isSameCall && dispatch_status === 'ASSIGNED') return null;
    const { view, me } = store.get();
    const tripId = trip?.trip_id ?? me?.trip_id ?? (view.stage === 'OVER' ? view.tripId : null);
    if (!tripId) {
      if (dispatch_status !== 'ENDED') return null;
      return call_status === 'CANCELED' ? { stage: 'OVER', over: 'CANCELED', tripId: null, shareId: null } : { stage: 'CALL' };
    }
    const found = await readTrip(tripId);
    const over = found.trip_id === tripId ? overOf(found, call_status) : null;
    if (!over) return null;
    const hadLeft = view.stage === 'OVER' && view.over === 'ALIGHTED' && view.tripId === tripId;
    return withFare({ stage: 'OVER', over: over === 'INTERRUPTED' && hadLeft ? 'ALIGHTED' : over, tripId, shareId: found.share_id });
  }

  async function readRide(first: Current, me: Me): Promise<View | null> {
    const details = await Promise.all([
      request<Boarding>('GET', `${path}/boarding`),
      request<{ vehicle: Vehicle }>('GET', `${path}/boarding-info`),
      request<Assignment>('GET', `${path}/assignment`),
    ]).catch((e) => {
      if (e instanceof ApiError && e.code === 'ASSIGNMENT_NOT_READY') return null;
      throw e;
    });
    const again = await readCurrent();
    if (!details || !again || snapshot(first) !== snapshot(again)) return null;
    const [boarding, { vehicle }, assignment] = details;
    if (boarding.trip_id !== me.trip_id || assignment.trip_id !== me.trip_id) return null;
    const hasDeparted = first.trip!.status === 'IN_PROGRESS';
    return {
      stage: hasDeparted ? 'RIDING' : 'BOARDING',
      ride: {
        me, hasDeparted, isBoarded: first.my_ride!.status === 'BOARDED', isPinChecked: boarding.is_pin_checked, vehicle,
        passengers: boarding.passengers, stops: assignment.stops, pickup: assignment.pickup, pin: assignment.party_pin,
      },
    };
  }

  async function readOnce(show: (view: View, me?: Me) => void): Promise<View | null> {
    const current = await readCurrent();
    if (current?.call.call_id !== callId || !current.trip || !current.my_ride) {
      show({ stage: 'CHECKING' });
      return readEnd(current?.call.call_id === callId);
    }
    const { call, trip, my_ride } = current;
    if (call.state_version < sequence.latest('CALL', callId)) return null;
    sequence.read('CALL', callId, call.state_version);
    const me = { call_id: callId, trip_id: trip.trip_id, participant_id: my_ride.participant_id };
    const { view, me: before } = store.get();
    if (my_ride.status === 'ALIGHTED' || my_ride.status === 'NO_SHOW') {
      const shareId = view.stage === 'OVER' && view.tripId === trip.trip_id ? view.shareId : null;
      const over = { stage: 'OVER', over: my_ride.status, tripId: trip.trip_id, shareId, ...(my_ride.status === 'ALIGHTED' ? { isPartyRiding: true } : {}) } as const;
      show(over, me);
      const found = shareId ? null : await readTrip(trip.trip_id).catch(() => null);
      return withFare({ ...over, shareId: shareId ?? found?.share_id ?? null });
    }
    show(!before || isSameMe(before, me) ? view : { stage: 'CHECKING' }, me);
    if (trip.status === 'ASSIGNED' && call.status === 'CONFIRMED') return { stage: 'PICKUP' };
    if (call.status !== 'BOARDED' || (trip.status === 'IN_PROGRESS' ? my_ride.status !== 'BOARDED' : trip.status !== 'ASSIGNED')) return null;
    return readRide(current, me);
  }

  async function read(isCurrent: () => boolean): Promise<View> {
    const show = (view: View, me?: Me) => {
      if (!isCurrent()) return;
      const keeps = view.stage === 'CHECKING' && store.get().view.stage === 'OVER';
      store.set({ ...(keeps ? {} : { view }), ...(me ? { me } : {}) });
    };
    for (let left = RETRIES; ; left--) {
      const found = await readOnce(show);
      if (found) return found;
      show({ stage: 'CHECKING' });
      if (!left) throw new ApiError(0, 'UNSTABLE', '운행 상태를 아직 확인하지 못했어요. 잠시 후 다시 확인할게요.');
      if (!isCurrent()) throw new ApiError(0, 'SUPERSEDED', '상태를 다시 확인하고 있어요.');
    }
  }

  const store = createSynced({ view: { stage: 'LOADING' }, me: null, error: '' } as State, read, (view) => store.set({ view }));

  return {
    ...store,
    onEvent(event: StreamEvent) {
      if (event.type === 'auth.ok') return void store.load();
      if (event.scope !== 'CALL' || event.scope_id !== callId) return;
      if (!isStateEvent(event) || sequence.isNew(event)) void store.load();
    },
  };
}

export const isWaitingFare = ({ over }: { over: Over }) => over === 'ALIGHTED' || over === 'COMPLETED';

export const canLeaveWait = ({ over, fare }: Extract<View, { stage: 'OVER' }>) => over !== 'COMPLETED' || fare === 'HELD';

export function waitText({ over, fare, isPartyRiding }: Extract<View, { stage: 'OVER' }>, canAlarm: boolean) {
  const alarm = canAlarm ? '앱을 닫거나 종료하셔도 알림으로 알려드려요' : '앱을 닫아도 괜찮아요. 요금은 이용 내역에서 볼 수 있어요';
  if (fare === 'HELD') return { note: '요금을 확인하고 있어요. 아직 내지 않아도 돼요', party: null, fare: '요금 확인 중', tips: ['확인이 끝나면 자동으로 결제 화면으로 넘어가요', alarm] };
  const tips = ['요금이 정해지면 자동으로 결제 화면으로 넘어가요', alarm];
  if (isPartyRiding) return { note: '동승자가 모두 내리면 최종 요금이 정해져요', party: '동승자 이동 중', fare: '요금 확정 대기 중', tips: ['마지막 일행이 내리면 요금이 확정돼요', ...tips] };
  if (over === 'COMPLETED') return { note: '운행이 끝나 최종 요금을 계산하고 있어요', party: null, fare: '최종 요금 계산 중', tips };
  return { note: '운행이 끝나면 최종 요금이 정해져요', party: null, fare: '요금 확정 대기 중', tips };
}

export const fareTripOf = (view: View): string | null => (view.stage === 'OVER' && view.fare === 'READY' ? view.tripId : null);

export const watchOf = (view: View): Watch => ({
  every: view.stage === 'OVER' && (isWaitingFare(view) ? view.fare === 'READY' : view.shareId || !view.tripId || view.over === 'CANCELED') ? null : EVERY_MS,
  deadline: null,
});

export const confirmedMe = ({ view }: { view: View }): Me | null => ('ride' in view ? view.ride.me : null);

export const tripOf = ({ view }: { view: View }): string | null => (canReport(view) ? view.ride.me.trip_id : null);

export const canReport = (view: View): view is Extract<View, { stage: 'BOARDING' | 'RIDING' }> => view.stage === 'RIDING' && view.ride.hasDeparted && view.ride.isBoarded;

export const boardedCount = ({ passengers }: Ride) => passengers.filter((p) => p.status === 'BOARDED').length;

export function boardingTitle(ride: Ride): string {
  if (!ride.isBoarded) return '아직 타지 않았어요';
  return boardedCount(ride) === ride.passengers.length ? '모두 탑승했어요' : '탑승 확인';
}

export function ridingTitle(stops: Stop[]): string {
  if (stops.length !== 1) return '택시에 타고 있어요';
  const { name } = stops[0];
  const last = name.charCodeAt(name.length - 1) - 0xac00;
  const isOpen = last >= 0 && last < 11172 && [0, 8].includes(last % 28);
  return `${name}${isOpen ? '로' : '으로'} 가고 있어요`;
}

export const arrivalOf = (eta: string | null, now: number) => (eta && Date.parse(eta) > now ? koreaTime(eta) : '');
export const stopTime = (eta: string | null, now: number) => (arrivalOf(eta, now) ? `${arrivalOf(eta, now)} 도착 예정` : '도착 시각을 확인하고 있어요');

export const seatOf = (seat: string | null) => SEATS[seat ?? ''] ?? '';
