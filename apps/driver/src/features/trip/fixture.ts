import type { Passenger, Trip } from './rules.ts';

export type Rider = [id: string, call: string, status: Passenger['status'], stop: number];

export function trip(riders: Rider[], more: Partial<Trip> = {}): Trip {
  const passengers = riders.map(([id, call_id, status]) => ({ participant_id: id, call_id, display_name: `${id}*`, status, alighted_at: null }));
  const stop = (sequence: number, own: Trip['stops'][0]['passengers']) =>
    ({ stop_id: `s${sequence}`, sequence, kind: sequence === 1 ? 'PICKUP' : 'DROPOFF', name: `곳${sequence}`, lat: 37.5, lng: 127, arrive_at: null, passengers: own }) as Trip['stops'][0];
  const places = [...new Set(riders.map(([, , , at]) => at))].sort((a, b) => a - b);
  return {
    trip_id: 't1', status: 'ASSIGNED', state_version: 5, pickup: null, entrance_name: '동문', pickup_at: null,
    boarding_deadline_at: '2026-12-28T13:18:00Z', started_at: null, meter_total_krw: null, passenger_count: riders.length,
    stops: [stop(1, passengers), ...places.map((at) => stop(at, passengers.filter((_, i) => riders[i][3] === at)))], ...more,
  } as Trip;
}
export const riding = (...riders: Rider[]) => trip(riders, { status: 'IN_PROGRESS' });
