import type { Position } from '../navigation/guide.ts';
import { dropoffs, isAlighted, meterProblem, names, people, type Trip } from './rules.ts';

export type Reason = 'VEHICLE_BREAKDOWN' | 'ACCIDENT' | 'ETC';
export const REASONS: [Reason, string][] = [['VEHICLE_BREAKDOWN', '차량 이상'], ['ACCIDENT', '사고'], ['ETC', '기타']];

const FRESH_MS = 60_000;

export const isFresh = (position: Position | null, now: number): position is Position => position !== null && Math.abs(now - position.time) <= FRESH_MS;

export const latest = (a: Position | null, b: Position | null) => (a && b ? (a.time > b.time ? a : b) : a ?? b);

type Input = { reason: Reason | null; meter: string; last: number | null; position: Position | null; now: number; gpsProblem: string };

export function interruptProblem({ reason, meter, last, position, now, gpsProblem }: Input): string {
  if (!reason) return '중단 사유를 골라 주세요.';
  return meterProblem(meter, last) || (isFresh(position, now) ? '' : gpsProblem || '지금 위치를 찾고 있어요.');
}

export const situationOf = (trip: Trip) =>
  JSON.stringify([trip.meter_total_krw, dropoffs(trip).map((stop) => [stop.stop_id, stop.passengers.map((p) => [p.participant_id, p.status])])]);

export function changeOf(before: Trip, now: Trip): string {
  if (situationOf(before) === situationOf(now)) return '';
  const old = people(before).filter(isAlighted).map((p) => p.participant_id);
  const left = people(now).filter((p) => isAlighted(p) && !old.includes(p.participant_id));
  return left.length ? `${names(left)} 님이 내렸어요.` : '운행 정보가 바뀌었어요.';
}
