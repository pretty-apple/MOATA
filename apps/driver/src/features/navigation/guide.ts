export type LatLng = { lat: number; lng: number };
export type Maneuver = LatLng & {
  type: 'turn' | 'fork' | 'arrive';
  modifier: 'left' | 'right' | 'uturn' | null;
  name: string;
  along_meters: number;
  point_id: string | null;
};
export type Route = { polyline: LatLng[]; maneuvers: Maneuver[] };
export type Position = LatLng & { accuracy: number; heading: number | null; time: number };
export type Progress = LatLng & { along: number; offMeters: number };
export type Places = Record<string, string>;
export type Guide = { along: number; legIndex: number; announced: string[] };

const METERS_PER_DEGREE = 111_195;
const MAX_ACCURACY_METERS = 50;
const MAX_OFF_METERS = 40;
const BACK_METERS = 30;
const NEAR_METERS = 60;
const FAR_METERS = 300;
const SIMILAR_METERS = 5;
const ARRIVE_METERS = 30;
const TURN_AROUND_METERS = 20;
const LOST_MS = 5000;
const MAX_GAP_MS = 3000;
const STRAY_METERS = 60;
const MOVING_MPS = 1;
const LAST_METERS = 30;
const ANNOUNCE_METERS = [LAST_METERS, 100, 300];
const CLOSE_METERS = 100;
const EARLY_METERS = 150;
const STRAIGHT_METERS = 2000;
const MAX_SPEECH_MS = 10_000;

const radians = (degrees: number) => (degrees * Math.PI) / 180;

function offset(from: LatLng, to: LatLng) {
  const scale = METERS_PER_DEGREE * Math.cos(radians((from.lat + to.lat) / 2));
  return { x: (to.lng - from.lng) * scale, y: (to.lat - from.lat) * METERS_PER_DEGREE };
}

export function metersBetween(from: LatLng, to: LatLng) {
  const { x, y } = offset(from, to);
  return Math.hypot(x, y);
}

function segments(route: Route) {
  let start = 0;
  const points = route.polyline.length === 1 ? [route.polyline[0], route.polyline[0]] : route.polyline;
  return points.slice(1).map((to, i) => {
    const from = points[i];
    const { x, y } = offset(from, to);
    const length = Math.hypot(x, y);
    const segment = { from, to, x, y, length, start, heading: ((Math.atan2(x, y) * 180) / Math.PI + 360) % 360 };
    start += length;
    return segment;
  });
}

const between = ({ from, to, length }: { from: LatLng; to: LatLng; length: number }, meters: number): LatLng => {
  const ratio = length ? meters / length : 0;
  return { lat: from.lat + (to.lat - from.lat) * ratio, lng: from.lng + (to.lng - from.lng) * ratio };
};

export function pointAt(route: Route, along: number): LatLng & { heading: number } {
  const all = segments(route);
  const segment = all.find((s) => along < s.start + s.length) ?? all[all.length - 1];
  const meters = Math.min(segment.length, Math.max(0, along - segment.start));
  return { ...between(segment, meters), heading: segment.heading };
}

export function strayFrom(route: Route, along: number, prevAlong: number, legIndex: number): LatLng & { heading: number } {
  const onRoute = pointAt(route, along);
  const scale = METERS_PER_DEGREE * Math.cos(radians(onRoute.lat));
  const around = [90, 270, 45, 315, 135, 225, 0, 180].map((turn) => {
    const angle = radians(onRoute.heading + turn);
    const point = {
      lat: onRoute.lat + (STRAY_METERS * Math.cos(angle)) / METERS_PER_DEGREE, lng: onRoute.lng + (STRAY_METERS * Math.sin(angle)) / scale,
      heading: onRoute.heading,
    };
    return { point, off: snapToRoute(route, { ...point, accuracy: 0, time: 0 }, prevAlong, legIndex).offMeters };
  });
  return around.reduce((best, one) => (one.off > best.off + 1 ? one : best)).point;
}

type Located = {
  coords: { latitude: number; longitude: number; accuracy: number | null; heading: number | null; speed: number | null };
  timestamp: number;
};

export function toPosition({ coords, timestamp }: Located): Position | null {
  const { latitude, longitude, accuracy, heading, speed } = coords;
  if (accuracy === null || accuracy < 0) return null;
  const moving = speed !== null && speed >= MOVING_MPS && heading !== null && heading >= 0;
  return { lat: latitude, lng: longitude, accuracy, heading: moving ? heading : null, time: timestamp };
}

export function carAt(route: Route, along: number, position: Position | null): LatLng & { heading: number } {
  const onRoute = pointAt(route, along);
  if (!position) return onRoute;
  const { x, y } = offset(onRoute, position);
  const { lat, lng } = Math.hypot(x, y) <= MAX_OFF_METERS ? onRoute : position;
  return { lat, lng, heading: position.heading ?? onRoute.heading };
}

export function sliceRoute(route: Route, from: number, to: number): LatLng[] {
  if (to <= from) return [];
  const inside = segments(route).filter((s) => s.start > from && s.start < to).map((s) => s.from);
  return [pointAt(route, from), ...inside, pointAt(route, to)].map(({ lat, lng }) => ({ lat, lng }));
}

/** 경로선 위에 진행 방향을 보일 자리. 끝에서부터 재서, 차가 나아가도 세모는 길 위에 그대로 있다. */
export function arrowsOn(line: LatLng[], gapMeters: number, most = 30) {
  if (line.length < 2) return [];
  const all = segments({ polyline: line, maneuvers: [] });
  const total = all[all.length - 1].start + all[all.length - 1].length;
  const count = Math.ceil(total / gapMeters) - 1;
  return Array.from({ length: Math.min(most, Math.max(0, count)) }, (_, i) => {
    const key = count - i;
    const along = total - key * gapMeters;
    const segment = all.find((s) => along < s.start + s.length) ?? all[all.length - 1];
    return { key, ...between(segment, along - segment.start), heading: segment.heading };
  });
}

const arrivals = (maneuvers: Maneuver[]) => maneuvers.filter((m) => m.type === 'arrive');
export const legStart = (maneuvers: Maneuver[], legIndex: number) => arrivals(maneuvers)[legIndex - 1]?.along_meters ?? 0;
export const legEnd = (maneuvers: Maneuver[], legIndex: number) => arrivals(maneuvers)[legIndex].along_meters;

export function snapToRoute(route: Route, position: Position, prevAlong: number, legIndex: number, toLegEnd = false): Progress {
  const all = segments(route);
  const first = legStart(route.maneuvers, legIndex);
  const last = legEnd(route.maneuvers, legIndex);

  function search(ahead: number): Progress | undefined {
    const low = Math.max(first, prevAlong - BACK_METERS);
    const high = Math.min(last, prevAlong + ahead);
    const found = all.filter((s) => s.start <= high && s.start + s.length >= low).map((s) => {
      const { x, y } = offset(s.from, position);
      const ratio = s.length ? (x * s.x + y * s.y) / s.length : 0;
      const meters = Math.min(s.length, high - s.start, Math.max(0, low - s.start, ratio));
      const point = between(s, meters);
      const gap = offset(point, position);
      const turned = position.heading === null || !s.length ? 0 : Math.abs(((s.heading - position.heading + 540) % 360) - 180);
      return { ...point, along: s.start + meters, offMeters: turned > 90 ? Infinity : Math.hypot(gap.x, gap.y) };
    });
    const closest = Math.min(...found.map((f) => f.offMeters));
    const moved = (f: Progress) => Math.abs(f.along - prevAlong) + (f.along < prevAlong ? BACK_METERS : 0);
    return found
      .filter((f, i) => f.offMeters <= Math.min(closest + SIMILAR_METERS, found[i - 1]?.offMeters ?? Infinity, found[i + 1]?.offMeters ?? Infinity))
      .sort((a, b) => moved(a) - moved(b) || b.along - a.along)[0];
  }

  let found: Progress | undefined;
  for (const ahead of toLegEnd ? [NEAR_METERS, FAR_METERS, Infinity] : [NEAR_METERS, FAR_METERS]) {
    found = search(ahead);
    if (!found || found.offMeters > MAX_OFF_METERS) continue;
    if (found.along < Math.min(last, prevAlong + ahead)) return found;
    const further = found.along < last ? snapToRoute(route, position, found.along, legIndex) : found;
    return further.offMeters < found.offMeters ? further : found;
  }
  const { lat, lng } = pointAt(route, prevAlong);
  return { lat, lng, along: prevAlong, offMeters: found?.offMeters ?? Infinity };
}

function isClose(maneuvers: Maneuver[], index: number) {
  const [before, maneuver] = [maneuvers[index - 1], maneuvers[index]];
  if (!before || !maneuver || before.type === 'arrive' || maneuver.type === 'arrive') return false;
  return maneuver.along_meters - before.along_meters <= CLOSE_METERS;
}

export function nextManeuver(maneuvers: Maneuver[], along: number, legIndex: number) {
  const arrival = arrivals(maneuvers)[legIndex];
  if (!arrival) return null;
  if (hasArrived(maneuvers, along, legIndex)) return { maneuver: arrival, metersLeft: Math.max(0, arrival.along_meters - along), then: null };
  const from = legIndex ? maneuvers.indexOf(arrivals(maneuvers)[legIndex - 1]) + 1 : 0;
  const leg = maneuvers.slice(from, maneuvers.indexOf(arrival) + 1);
  const start = legStart(maneuvers, legIndex);
  const turning = leg[0].modifier === 'uturn' && leg[0].along_meters === start && along - start < TURN_AROUND_METERS;
  const maneuver = turning ? leg[0] : leg.find((m) => m.along_meters >= along) ?? arrival;
  const index = maneuvers.indexOf(maneuver);
  const then = !isClose(maneuvers, index) && isClose(maneuvers, index + 1) ? maneuvers[index + 1] : null;
  return { maneuver, metersLeft: Math.max(0, maneuver.along_meters - along), then };
}

export function hasArrived(maneuvers: Maneuver[], along: number, legIndex: number) {
  const arrival = arrivals(maneuvers)[legIndex];
  return arrival !== undefined && arrival.along_meters - along <= ARRIVE_METERS;
}

export type Off = { since: number | null; last: number | null };
export const startOff: Off = { since: null, last: null };

export function trackOff({ since, last }: Off, offMeters: number, time: number): Off {
  if (offMeters <= MAX_OFF_METERS) return { since: null, last: time };
  return { since: since !== null && last !== null && time - last <= MAX_GAP_MS ? since : time, last: time };
}

export const isOff = ({ since, last }: Off) => since !== null && last !== null && last - since >= LOST_MS;

export const startGuide = (): Guide => ({ along: 0, legIndex: 0, announced: [] });

export function advanceLeg(guide: Guide, route: Route): Guide {
  const legIndex = guide.legIndex + 1;
  if (legIndex >= arrivals(route.maneuvers).length) return guide;
  return { ...guide, legIndex, along: legStart(route.maneuvers, legIndex) };
}

const ACTIONS = {
  turn: { left: '좌회전하세요', right: '우회전하세요', uturn: '유턴하세요' },
  fork: { left: '왼쪽 길로 가세요', right: '오른쪽 길로 가세요', uturn: '유턴하세요' },
};

export function distanceText(meters: number) {
  return meters >= 1000 ? `${(meters / 1000).toFixed(1)}km` : `${Math.round(meters / 10) * 10}m`;
}

const AFTER = {
  turn: { left: '좌회전한 뒤', right: '우회전한 뒤', uturn: '유턴한 뒤' },
  fork: { left: '왼쪽 길로 간 뒤', right: '오른쪽 길로 간 뒤', uturn: '유턴한 뒤' },
};

function actionText({ type, modifier }: Maneuver, then: Maneuver | null = null): string {
  if (type === 'arrive') return '목적지에 도착했습니다';
  const way = modifier ?? 'right';
  return then ? `${AFTER[type][way]} 바로 ${actionText(then)}` : ACTIONS[type][way];
}

export function instructionText(maneuver: Maneuver, metersLeft: number, then: Maneuver | null = null) {
  if (maneuver.type === 'arrive') {
    return metersLeft <= ARRIVE_METERS ? actionText(maneuver) : `${distanceText(metersLeft)} 앞에 목적지가 있습니다`;
  }
  const action = actionText(maneuver, then);
  if (!metersLeft) return action;
  return metersLeft < 10 ? `잠시 후 ${action}` : `${distanceText(metersLeft)} 앞에서 ${action}`;
}

export function announceText(maneuver: Maneuver, metersLeft: number, then: Maneuver | null = null, places: Places = {}) {
  if (metersLeft >= STRAIGHT_METERS) return `약 ${distanceText(metersLeft)} 계속 직진하세요`;
  const { type, name, point_id } = maneuver;
  if (type === 'arrive') return `${(point_id && places[point_id]) || '목적지'}에 도착했습니다`;
  if (metersLeft <= LAST_METERS) return actionText(maneuver);
  const distance = distanceText(metersLeft > 100 ? Math.round(metersLeft / 100) * 100 : metersLeft);
  const road = name && !then ? `${name} ${type === 'fork' ? '방면' : '방면으로'} ` : '';
  return `${distance} 앞에서 ${road}${actionText(maneuver, then)}`;
}

export function createSpeaker({ speak, stop }: { speak: (text: string, onEnd: () => void) => void; stop: () => void }) {
  let turn = 0;
  let startedAt = -Infinity;
  let waiting: string | null = null;
  let isFirst = false;
  function start(text: string, now: number, first = false) {
    const mine = ++turn;
    startedAt = now;
    waiting = null;
    isFirst = first;
    stop();
    speak(text, () => {
      if (mine !== turn) return;
      startedAt = -Infinity;
      if (waiting !== null) start(waiting, Date.now());
    });
  }
  return (text: string | null, now: number, urgent = false, first = false) => {
    const speaking = now - startedAt < MAX_SPEECH_MS;
    if (text !== null) {
      if (!first && speaking && (isFirst || !urgent)) waiting = text;
      else start(text, now, first);
      return;
    }
    if (speaking && isFirst && !urgent) {
      waiting = null;
      return;
    }
    turn += 1;
    startedAt = -Infinity;
    waiting = null;
    stop();
  };
}

export const spokenText = (text: string) => text.replace(/(\d)km/, '$1킬로미터').replace(/(\d)m/, '$1미터');

export function moveGuide(
  guide: Guide, route: Route, position: Position, places: Places = {},
): { guide: Guide; announce: string | null; offMeters?: number } {
  if (position.accuracy > MAX_ACCURACY_METERS) return { guide, announce: null };
  const { maneuvers } = route;
  const snapped = snapToRoute(route, position, guide.along, guide.legIndex);
  const along = hasArrived(maneuvers, guide.along, guide.legIndex) ? Math.max(guide.along, snapped.along) : snapped.along;
  const moved = { ...guide, along };
  const { offMeters } = snapped;
  const next = nextManeuver(maneuvers, along, guide.legIndex);
  if (!next || offMeters > MAX_OFF_METERS) return { guide: moved, announce: null, offMeters };
  const { maneuver, metersLeft, then } = next;
  const index = maneuvers.indexOf(maneuver);
  const isOnce = maneuver.type === 'arrive' || isClose(maneuvers, index);
  const reached = (isOnce ? [LAST_METERS] : ANNOUNCE_METERS).filter((limit) => metersLeft <= limit).map((limit) => `${index}:${limit}`);
  if (metersLeft >= STRAIGHT_METERS) reached.push(`${index}:straight`);
  const passed = maneuvers.slice(0, index).flatMap((_, i) => ANNOUNCE_METERS.map((limit) => `${i}:${limit}`));
  const added = [...passed, ...reached].filter((key) => !guide.announced.includes(key));
  const isTooLate = metersLeft <= EARLY_METERS && reached[0] === `${index}:300`;
  const isNew = reached.length > 0 && added.includes(reached[0]) && !isTooLate;
  return {
    guide: added.length ? { ...moved, announced: [...guide.announced, ...added] } : moved,
    announce: isNew ? announceText(maneuver, metersLeft, then, places) : null,
    offMeters,
  };
}
