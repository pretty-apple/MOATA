import { distance } from '../ride-request/format.ts';
import type { LatLng } from '../riding/map-props.ts';

export type Fix = LatLng & { accuracy: number | null; at: number };
export type Guidance =
  | { kind: 'LOCATING' | 'WAIT' | 'CAR_LATE' | 'CAR_NEAR' }
  | { kind: 'CROSS'; meters: number }
  | { kind: 'WALK'; meters: number; turn: number | null; isFar: boolean }
  | { kind: 'CAR'; meters: number; turn: number | null };
export type FindInput = {
  isHidden: boolean;
  fix: Fix | null;
  heading: number | null;
  pickup: LatLng;
  line: LatLng[];
  crossing: LatLng | null;
  isArrived: boolean;
  car: LatLng | null;
  isCarLate: boolean;
  now: number;
};
type Crossing = LatLng & { meters: number };
type Answer = { crossing?: unknown };
export type CrossingCount = { answer: Answer | null; streak: number; place: LatLng | null };

const METERS_PER_DEGREE = 111_195;
const [FRESH_MS, SURE_METERS, CROSSING_SURE_METERS] = [10_000, 50, 20];
const [CROSS_METERS, AHEAD_METERS, FAR_METERS] = [60, 25, 1000];
const [WAIT_IN, WAIT_OUT, CAR_IN, CAR_OUT] = [25, 40, 20, 30];
const TWICE = 2;

const offset = (from: LatLng, to: LatLng) => ({
  east: (to.lng - from.lng) * METERS_PER_DEGREE * Math.cos((from.lat * Math.PI) / 180),
  north: (to.lat - from.lat) * METERS_PER_DEGREE,
});

export function metersBetween(from: LatLng, to: LatLng) {
  const { east, north } = offset(from, to);
  return Math.hypot(east, north);
}

export function bearing(from: LatLng, to: LatLng) {
  const { east, north } = offset(from, to);
  return (Math.atan2(east, north) * 180) / Math.PI;
}

export const wrap = (degrees: number) => ((((degrees + 180) % 360) + 360) % 360) - 180;

export const headingOf = ({ trueHeading, accuracy }: { trueHeading: number; accuracy: number }) =>
  accuracy > 0 && trueHeading !== -1 && Number.isFinite(trueHeading) ? (trueHeading + 360) % 360 : null;

function between(a: LatLng, b: LatLng, share: number): LatLng {
  return { lat: a.lat + (b.lat - a.lat) * share, lng: a.lng + (b.lng - a.lng) * share };
}

function metersAlong(line: LatLng[], point: LatLng) {
  let [passed, best, nearest] = [0, 0, Infinity];
  for (let i = 1; i < line.length; i++) {
    const [step, mine] = [offset(line[i - 1], line[i]), offset(line[i - 1], point)];
    const length = Math.hypot(step.east, step.north);
    const share = length ? Math.min(1, Math.max(0, (mine.east * step.east + mine.north * step.north) / length ** 2)) : 0;
    const away = metersBetween(between(line[i - 1], line[i], share), point);
    if (away < nearest) [best, nearest] = [passed + length * share, away];
    passed += length;
  }
  return { passed: best, away: nearest };
}

export function routeAhead(here: LatLng, line: LatLng[], pickup: LatLng): { target: LatLng; meters: number } {
  if (line.length < 2) return { target: pickup, meters: metersBetween(here, pickup) };
  const path = [...line, pickup];
  const { passed, away } = metersAlong(path, here);
  let left = passed + AHEAD_METERS;
  let target: LatLng | null = null;
  let total = 0;
  for (let i = 1; i < path.length; i++) {
    const length = metersBetween(path[i - 1], path[i]);
    if (!target && left < length) target = between(path[i - 1], path[i], left / length);
    left -= length;
    total += length;
  }
  return { target: target ?? pickup, meters: total - passed + away };
}

export const isSure = (fix: Fix | null, now: number): fix is Fix => !!fix && now - fix.at <= FRESH_MS && fix.accuracy !== null && fix.accuracy <= SURE_METERS;

export function findNext({ isHidden, fix, heading, pickup, line, crossing, isArrived, car, isCarLate, now }: FindInput, last: Guidance | null): Guidance | null {
  if (isHidden) return null;
  if (!isSure(fix, now)) return { kind: 'LOCATING' };
  const turnTo = (target: LatLng) => (heading === null ? null : wrap(bearing(fix, target) - heading));
  if (crossing) {
    const meters = line.length > 1 ? Math.max(0, metersAlong(line, crossing).passed - metersAlong(line, fix).passed) : metersBetween(fix, crossing);
    if (meters <= CROSS_METERS) return { kind: 'CROSS', meters };
  }
  if (!isArrived) {
    if (metersBetween(fix, pickup) <= (last?.kind === 'WAIT' ? WAIT_OUT : WAIT_IN)) return { kind: 'WAIT' };
    const { target, meters } = routeAhead(fix, line, pickup);
    const isFar = meters > FAR_METERS;
    return { kind: 'WALK', meters, turn: isFar ? null : turnTo(target), isFar };
  }
  if (!car || isCarLate) return { kind: 'CAR_LATE' };
  const meters = metersBetween(fix, car);
  if (meters <= (last?.kind === 'CAR_NEAR' ? CAR_OUT : CAR_IN)) return { kind: 'CAR_NEAR' };
  return { kind: 'CAR', meters, turn: turnTo(car) };
}

const isWithin = (value: unknown, limit: number) => typeof value === 'number' && Math.abs(value) <= limit;

export function crossingOf({ crossing }: Answer): Crossing | null {
  const found = crossing as Partial<Crossing> | null | undefined;
  return found && isWithin(found.lat, 90) && isWithin(found.lng, 180) && typeof found.meters === 'number' && found.meters >= 0 ? (found as Crossing) : null;
}

export const NO_CROSSING: CrossingCount = { answer: null, streak: 0, place: null };

export function nextCrossing(was: CrossingCount, answer: Answer | null, accuracy: number | null): CrossingCount {
  if (!answer || answer === was.answer) return was;
  const found = crossingOf(answer);
  const streak = found ? Math.max(0, was.streak) + 1 : Math.min(0, was.streak) - 1;
  const isSure = accuracy !== null && accuracy <= CROSSING_SURE_METERS;
  if (found) return { answer, streak, place: was.place || (streak >= TWICE && isSure) ? found : null };
  return { answer, streak, place: streak <= -TWICE ? null : was.place };
}

export function turnWords(turn: number) {
  const size = Math.abs(turn);
  if (size <= 20) return '그대로 앞으로';
  if (size > 160) return '뒤로';
  return `${turn > 0 ? '오른쪽' : '왼쪽'}${size <= 70 ? ' 앞으로' : size <= 110 ? '으로' : ' 뒤로'}`;
}

const inWords = (meters: number) => distance(Math.max(5, Math.round(meters / (meters < 100 ? 5 : 10)) * (meters < 100 ? 5 : 10)));
const minutesOf = (seconds: number | null) => (seconds === null ? '' : `약 ${Math.max(1, Math.ceil(seconds / 60))}분`);

type About = { walkSeconds: number | null; carSeconds: number | null; isDenied: boolean };

export function cardOf(guidance: Guidance, { walkSeconds, carSeconds, isDenied }: About): { title: string; sub: string } {
  switch (guidance.kind) {
    case 'LOCATING':
      return isDenied ? { title: '내 위치를 볼 수 없어요', sub: '위치를 허용하면 길을 알려 드려요' } : { title: '내 위치를 찾고 있어요', sub: '잠시만 기다려 주세요' };
    case 'CROSS':
      return { title: '길을 건너가세요', sub: `${guidance.meters < 5 ? '바로' : inWords(guidance.meters)} 앞 횡단보도를 이용하세요` };
    case 'WAIT':
      return { title: '여기서 기다리세요', sub: ['차가 오고 있어요', minutesOf(carSeconds)].filter(Boolean).join(' · ') };
    case 'WALK': {
      const walking = walkSeconds === null ? '승차 지점으로 가는 길이에요' : `걸어서 ${minutesOf(walkSeconds)}`;
      if (guidance.isFar) return { title: `승차 지점까지 ${inWords(guidance.meters)}`, sub: walking };
      if (guidance.turn === null) return { title: `승차 지점까지 ${inWords(guidance.meters)}`, sub: '방향을 확인하고 있어요' };
      return { title: `${turnWords(guidance.turn)} ${inWords(guidance.meters)}`, sub: walkSeconds === null ? walking : `승차 지점까지 ${walking}` };
    }
    case 'CAR_LATE':
      return { title: '잠시 기다려 주세요', sub: '차량 위치가 늦어지고 있어요' };
    case 'CAR_NEAR':
      return { title: '바로 근처예요', sub: '차량 번호를 확인하세요' };
    case 'CAR':
      if (guidance.turn === null) return { title: `차까지 ${inWords(guidance.meters)}`, sub: '방향을 확인하고 있어요' };
      return { title: `${turnWords(guidance.turn)} ${inWords(guidance.meters)}`, sub: Math.abs(guidance.turn) <= 20 ? '잘 가고 있어요' : '차가 도착했어요' };
  }
}

const USE_CROSSWALK = '길을 건널 때는 횡단보도를 이용하세요.';
const TURN_PHONE = '휴대폰을 8자 모양으로 움직여 주세요.';

export function noteOf(guidance: Guidance, carSeconds: number | null): { title: string; body?: string } | null {
  switch (guidance.kind) {
    case 'LOCATING':
      return null;
    case 'CROSS':
      return { title: '신호를 확인하고 건너세요.', body: '승차 지점이 길 건너편이에요.' };
    case 'WAIT':
      return { title: '승차 지점에 잘 왔어요.', body: '차 쪽으로 걸어가지 않아도 돼요.' };
    case 'WALK':
      if (guidance.turn === null && !guidance.isFar) return { title: TURN_PHONE, body: USE_CROSSWALK };
      return { title: carSeconds === null ? '차가 오고 있어요' : `차가 오고 있어요 · ${minutesOf(carSeconds)} 뒤 도착`, body: USE_CROSSWALK };
    case 'CAR_LATE':
      return { title: '지금 자리에서 기다려 주세요.', body: '새 위치를 받으면 다시 안내해요.' };
    case 'CAR_NEAR':
      return { title: '번호가 같은 차에만 타세요.', body: '보이지 않으면 기사님께 메시지를 보내세요.' };
    case 'CAR':
      if (guidance.turn === null) return { title: TURN_PHONE, body: USE_CROSSWALK };
      return { title: USE_CROSSWALK, body: '화살표는 차가 있는 쪽을 곧게 가리켜요.' };
  }
}

const [NEAR_PICKUP_METERS, NEAR_CROSSING_METERS] = [200, 100];

export const pollMs = (here: LatLng | null, pickup: LatLng | null, crossing: LatLng | null) =>
  here && ((pickup && metersBetween(here, pickup) <= NEAR_PICKUP_METERS) || (crossing && metersBetween(here, crossing) <= NEAR_CROSSING_METERS)) ? 5000 : 10_000;
