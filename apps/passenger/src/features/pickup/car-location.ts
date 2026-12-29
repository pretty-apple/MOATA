import type { StreamEvent } from '@moata/shared/src/sequence.ts';

import { distance } from '../ride-request/format.ts';

export type Car = { seq: number; recorded_at: string; lat: number; lng: number };
type Place = { lat?: number; lng?: number };

const LATE_MS = 15_000;

const isWithin = (value: unknown, limit: number) => typeof value === 'number' && Math.abs(value) <= limit;

export function nextCar(car: Car | null, { type, scope_id, data }: StreamEvent, tripId: string): Car | null {
  if (type !== 'driver.location.updated' || scope_id !== tripId || data?.trip_id !== tripId) return car;
  const { seq, recorded_at, lat, lng } = data;
  const at = Date.parse(recorded_at);
  if (!Number.isInteger(seq) || Number.isNaN(at) || !isWithin(lat, 90) || !isWithin(lng, 180)) return car;
  const gap = car ? at - Date.parse(car.recorded_at) || seq - car.seq : 1;
  return gap > 0 ? { seq, recorded_at, lat, lng } : car;
}

export const isLate = (car: Car, now: number | null) => now === null || now - Date.parse(car.recorded_at) > LATE_MS;

export function distanceText(car: Car, { lat, lng }: Place): string | null {
  if (lat === undefined || lng === undefined) return null;
  const north = (car.lat - lat) * 111_195;
  const east = (car.lng - lng) * 111_195 * Math.cos((lat * Math.PI) / 180);
  const meters = Math.round(Math.hypot(north, east) / 10) * 10;
  return meters < 50 ? '바로 근처' : `직선으로 약 ${distance(meters)}`;
}

export const arrivalText = (seconds: number | null | undefined) =>
  seconds == null ? null : seconds < 60 ? '곧 도착' : `약 ${Math.ceil(seconds / 60)}분 뒤`;
