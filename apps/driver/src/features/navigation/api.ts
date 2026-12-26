import { ApiError } from '@moata/shared';

import { api } from '../auth/api';
import type { LatLng, Route } from './guide';
import { routeBody, type Leg } from './trip';

type Passenger = { participant_id: string; call_id: string; display_name: string };
export type Stop = LatLng & { stop_id: string; sequence: number; name: string; passengers: Passenger[] };
export type Trip = {
  trip_id: string;
  driver_start: LatLng;
  origin_name: string;
  pickup: LatLng & { name: string; bay_name: string };
  pickup_at: string;
  passenger_count: number;
  party_count: number;
  stops: Stop[];
};
export type Directions = Route & { status: string; legs: Leg[] };

export async function loadRoute(trip: Trip, stage: number, from: LatLng & { heading?: number | null }) {
  const route = await api.request<Directions>('POST', '/driver/nav-demo/route', { body: routeBody(trip, stage, from) });
  if (route.status !== 'OK') throw new ApiError(0, route.status, '경로를 찾지 못했어요');
  return route;
}

export async function loadTrip(): Promise<{ trip: Trip; route: Directions }> {
  const trip = await api.request<Trip>('GET', '/driver/nav-demo/trip');
  return { trip, route: await loadRoute(trip, 0, trip.driver_start) };
}
