import { metersBetween, type LatLng, type Position } from '../navigation/guide.ts';
import { MAX_AGE_MS } from '../navigation/trip.ts';

export type Passenger = {
  participant_id: string; call_id: string; display_name: string; alighted_at: string | null;
  status: 'WAITING' | 'CHECKED_IN' | 'PIN_VERIFIED' | 'RECHECK' | 'BOARDED' | 'ALIGHTED';
};
export type Stop = LatLng & { stop_id: string; sequence: number; kind: 'PICKUP' | 'DROPOFF'; name: string; arrive_at: string | null; passengers: Passenger[] };
export type Trip = {
  trip_id: string; status: 'ASSIGNED' | 'IN_PROGRESS' | 'COMPLETED' | 'CANCELED' | 'INTERRUPTED'; state_version: number;
  pickup: (LatLng & { name: string; bay_id: string; bay_name: string }) | null; entrance_name: string | null; pickup_at: string | null;
  boarding_deadline_at: string | null; started_at: string | null; meter_total_krw: number | null; passenger_count: number; stops: Stop[];
  via?: (LatLng & { name: string; is_passed: boolean }) | null;
  outdated?: boolean; moved?: { count: number; name: string }; // 서버 값이 아니라 앱이 붙인다
};
export type Party = { callId: string; order: number; members: Passenger[] };
export type Saving = { type: 'arrive' | 'start' | 'complete' | 'interrupt' | 'via' } | { type: 'alight' | 'board' | 'no-show'; ids: string[] };

const MAX_ACCURACY_METERS = 50;
const MAX_METER = 2 ** 31 - 1;

export const isBoarded = (p: Passenger) => p.status === 'BOARDED';
export const isAlighted = (p: Passenger) => p.status === 'ALIGHTED';

export const people = (trip: Trip) => [...new Map(trip.stops.flatMap((s) => s.passengers).map((p) => [p.participant_id, p])).values()];

// 단독 호출은 대표 한 명만 명단에 있어, 명단이 한 명이면 서버가 센 인원을 쓴다.
export const headcount = (trip: Trip, members: Passenger[]) =>
  members.length && people(trip).length === 1 ? trip.passenger_count : members.length;

export function screenOf(trip: Trip) {
  const all = people(trip);
  if (trip.status === 'IN_PROGRESS') {
    if (!all.some(isBoarded)) return 'FINISH';
    return currentStop(trip) ? 'DROP' : 'MISSING';
  }
  if (trip.status !== 'ASSIGNED') return 'ENDED';
  if (trip.boarding_deadline_at === null) return 'ARRIVE';
  if (!all.length) return 'EMPTY';
  return all.every(isBoarded) ? 'DEPART' : 'BOARD';
}

export function viewOf(trip: Trip, interrupting: boolean) {
  const screen = screenOf(trip);
  return interrupting && screen === 'DROP' ? 'INTERRUPT' : screen;
}

export function parties(trip: Trip): Party[] {
  const all = people(trip);
  return [...new Set(all.map((p) => p.call_id))].map((callId, i) => ({ callId, order: i + 1, members: all.filter((p) => p.call_id === callId) }));
}

export function pickupKey(trip: Trip) {
  const stop = trip.stops.find((s) => s.kind === 'PICKUP');
  return stop ? [stop.stop_id, stop.lat, stop.lng].join() : '';
}

export const dropoffs = (trip: Trip) => trip.stops.filter((s) => s.kind === 'DROPOFF').sort((a, b) => a.sequence - b.sequence);
export const currentStop = (trip: Trip) => dropoffs(trip).find((s) => s.passengers.some(isBoarded));

export function nextParty(trip: Trip): Party | undefined {
  const here = currentStop(trip)?.passengers.filter(isBoarded) ?? [];
  const party = parties(trip).find((one) => one.callId === here[0]?.call_id);
  return party && { ...party, members: here.filter((p) => p.call_id === party.callId) };
}

export function nextGoal(trip: Trip): string | null {
  const screen = screenOf(trip);
  if (screen === 'ARRIVE') return trip.stops.find((s) => s.kind === 'PICKUP')?.stop_id ?? null;
  return screen === 'DEPART' || screen === 'DROP' ? currentStop(trip)?.stop_id ?? null : null;
}

export function goalsOf(trip: Trip): string[] {
  if (nextGoal(trip) === null) return [];
  const pickups = screenOf(trip) === 'ARRIVE' ? trip.stops.filter((s) => s.kind === 'PICKUP') : [];
  return [...pickups, ...dropoffs(trip).filter((s) => !s.passengers.every(isAlighted))].map((s) => s.stop_id);
}

export function lastAlightedAt(trip: Trip): number | null {
  const last = Math.max(...people(trip).map((p) => Date.parse(p.alighted_at ?? '')));
  return Number.isFinite(last) ? last : null;
}

export const alightings = (trip: Trip) => dropoffs(trip).flatMap((stop) => {
  const left = stop.passengers.filter(isAlighted).sort((a, b) => Date.parse(a.alighted_at ?? '') - Date.parse(b.alighted_at ?? ''));
  return [...new Set(left.map((p) => `${p.call_id}/${p.alighted_at}`))].map((key) => {
    const members = left.filter((p) => `${p.call_id}/${p.alighted_at}` === key);
    return { stop, members, at: members[0].alighted_at };
  });
});

export function meterProblem(text: string, last: number | null): string {
  if (!text) return '미터 금액을 입력해 주세요.';
  if (Number(text) < (last ?? 0)) return '앞에서 입력한 금액보다 작을 수 없어요.';
  return Number(text) > MAX_METER ? '미터 금액을 확인해 주세요.' : '';
}

export const canArrive = (position: Position | null, now: number): position is Position =>
  position !== null && Math.abs(now - position.time) <= MAX_AGE_MS && position.accuracy <= MAX_ACCURACY_METERS;

const ARRIVAL_METERS = 100;

export function isNearPickup(trip: Trip, position: Position | null, now: number) {
  const pickup = trip.stops.find((s) => s.kind === 'PICKUP');
  return !!pickup && canArrive(position, now) && metersBetween(position, pickup) <= ARRIVAL_METERS;
}

const LOST_MS = 10_000;

/** 하차 버튼을 켤지. 정확한 위치가 10초 넘게 없으면 거리를 알 수 없으니 기사가 보고 누르게 한다. */
export function dropState(stop: LatLng, position: Position | null, seenAt: number, now: number): 'NEAR' | 'FAR' | 'LOST' {
  if (canArrive(position, now)) return metersBetween(position, stop) <= ARRIVAL_METERS ? 'NEAR' : 'FAR';
  return now - seenAt >= LOST_MS ? 'LOST' : 'FAR';
}

// 지나가기만 하는 차를 거른다. GPS가 튀는 만큼은 멈춘 것으로 본다
const STILL_METERS = 15;
const STAY_MS = 5000;
export type Stay = { at: LatLng; since: number; last: number } | null;

/** 승차장 근처에서 멈춘 자리와 때. 근처를 벗어나거나 움직이거나 위치가 끊기면 처음부터 다시 잰다. */
export function stayNear(old: Stay, trip: Trip, position: Position | null, now: number): Stay {
  if (!position || !isNearPickup(trip, position, now)) return null;
  const { lat, lng, time } = position;
  const isStill = old && time - old.last <= MAX_AGE_MS && metersBetween(old.at, position) <= STILL_METERS;
  return isStill ? { ...old, last: time } : { at: { lat, lng }, since: time, last: time };
}

export const hasStayed = (stay: Stay, position: Position | null) => !!stay && !!position && position.time - stay.since >= STAY_MS;

export const isLate = (trip: Trip, now: number | null) => now !== null && trip.boarding_deadline_at !== null && Date.parse(trip.boarding_deadline_at) <= now;
export const waiting = ({ members }: Party) => members.filter((p) => !isBoarded(p));

/** 물어볼 일행. 고른 일행이 먼저고, '미탑승'으로 답한 일행은 승차 마감이 지나야 다시 묻는다. */
export function askedParty(trip: Trip, { chosen, absent }: { chosen: string | null; absent: string[] }, late: boolean): Party | undefined {
  if (screenOf(trip) !== 'BOARD') return undefined;
  const left = parties(trip).filter((party) => waiting(party).length);
  return left.find((party) => party.callId === chosen) ?? left.find((party) => !absent.includes(late ? `${party.callId}/late` : party.callId));
}

export function whoAsked(trip: Trip, party: Party): string {
  const [first] = waiting(party);
  return `${first.display_name} 님${headcount(trip, party.members) > 1 ? ' 일행이' : '이'}`;
}

export function concerns({ type, data }: { type: string; data: any }, trip: Trip): boolean {
  if (type === 'auth.ok') return true;
  if (data?.trip_id) return data.trip_id === trip.trip_id;
  return people(trip).some((p) => p.call_id === data?.call_id);
}

export const isBoarding = (trip: Trip) => trip.status === 'ASSIGNED' && trip.boarding_deadline_at !== null;

export const waitsForVia = (trip: Trip) => trip.status === 'IN_PROGRESS' && trip.via?.is_passed === false;

export const names = (members: Passenger[]) => members.map((p) => p.display_name).join(', ');

// 경유지 통과는 순번을 올리지 않는다. 순번이 같으면 통과 전에 읽은 상세를 버린다.
const isBeforeVia = (old: Trip, next: Trip) => old.state_version === next.state_version && !!old.via?.is_passed && next.via?.is_passed === false;
export const newer = (old: Trip | null, next: Trip) => (old && (old.state_version > next.state_version || isBeforeVia(old, next)) ? old : next);

const movedStop = (old: Trip, next: Trip) => (next.status !== 'IN_PROGRESS' ? undefined : dropoffs(next).find((stop) => {
  const before = old.stops.find((s) => s.stop_id === stop.stop_id);
  return before && !stop.passengers.every(isAlighted) && (before.name !== stop.name || before.lat !== stop.lat || before.lng !== stop.lng);
}));

export function follow(old: Trip | null, next: Trip): Trip {
  if (!old || newer(old, next) === old) return old ?? next;
  const stop = movedStop(old, next);
  if (stop) return { ...next, moved: { count: (old.moved?.count ?? 0) + 1, name: stop.name } };
  return old.moved ? { ...next, moved: old.moved } : next;
}

export const isOver = (trip: Trip) => trip.status !== 'ASSIGNED' && trip.status !== 'IN_PROGRESS';
export const isOutdated = (trip: Trip, needed: number) => !isOver(trip) && trip.state_version < needed;

export function isDone(saving: Saving, trip: Trip): boolean {
  if (saving.type === 'alight') return saving.ids.every((id) => people(trip).some((p) => p.participant_id === id && isAlighted(p)));
  if (saving.type === 'board') return saving.ids.every((id) => people(trip).some((p) => p.participant_id === id && isBoarded(p)));
  if (saving.type === 'no-show') return !people(trip).some((p) => saving.ids.includes(p.participant_id));
  if (saving.type === 'via') return trip.via?.is_passed === true;
  if (saving.type === 'complete') return trip.status === 'COMPLETED';
  if (saving.type === 'interrupt') return trip.status === 'INTERRUPTED';
  if (saving.type === 'start') return trip.status !== 'ASSIGNED' && trip.status !== 'CANCELED';
  return trip.boarding_deadline_at !== null;
}
