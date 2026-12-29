import type { Current, Me } from './duty.ts';

export type Preferences = { is_dispatch_notification_enabled: boolean; is_pool_dispatch_enabled: boolean };
export const preferencesPath = '/driver/me/dispatch-preferences';
export const endPath = '/driver/shifts/current/end';

export function canEnd(me: Me | null, current: Current | null) {
  return !!me?.shift && current?.duty_status === 'ONLINE' && !current.trip && !current.pending_request &&
    (current.shift_id === undefined || current.shift_id === me.shift.shift_id);
}

export const reasons = {
  CANNOT_ARRIVE_ON_TIME: '제시간에 도착하기 어려워요',
  VEHICLE_BREAKDOWN: '차량이 고장 났어요',
  ETC: '기타',
};

type Rider = { participant_id: string; call_id: string; status: string };
type Stop = { kind: string; passengers?: Rider[]; arrive_at?: string; eta?: string | null };
export function pickupParties(stops: Stop[]) {
  const groups = new Map<string, Rider[]>();
  for (const stop of stops) {
    if (stop.kind !== 'PICKUP') continue;
    for (const rider of stop.passengers ?? []) {
      const party = groups.get(rider.call_id) ?? [];
      if (!party.some(p => p.participant_id === rider.participant_id)) party.push(rider);
      groups.set(rider.call_id, party);
    }
  }
  return [...groups].map(([call_id, passengers]) => ({ call_id, passengers }));
}

export function beforeBoarding(current: Current | null, id: string) {
  const trip = current?.trip as { trip_id?: string; status?: string; trip_status?: string; state_version?: number;
    parties?: { passengers: { status: string }[] }[]; stops?: Stop[] } | null;
  if (!id || current?.duty_status !== 'ASSIGNED' || trip?.trip_id !== id ||
      (trip.status ?? trip.trip_status) !== 'ASSIGNED') return false;
  const parties = trip.parties ?? pickupParties(trip.stops ?? []);
  return parties.length > 0 && parties.every(group => group.passengers.length > 0 &&
    group.passengers.every(p => ['WAITING', 'CHECKED_IN', 'PIN_VERIFIED', 'RECHECK'].includes(p.status)));
}

export function canCancel(current: Current | null, id: string, version: number) {
  const trip = current?.trip as { state_version?: number } | null;
  return beforeBoarding(current, id) && Number.isSafeInteger(version) && version >= 0 &&
    (trip?.state_version === undefined || trip.state_version === version);
}
