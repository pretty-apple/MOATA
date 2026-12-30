import {
  advanceLeg, hasArrived, isOff, legEnd, legStart, moveGuide, pointAt, sliceRoute, snapToRoute, startGuide, startOff, strayFrom, trackOff,
  type Guide, type LatLng, type Maneuver, type Off, type Places, type Position, type Route,
} from './guide.ts';

export type Leg = { distance_meters: number; duration_seconds: number };
export type TripState<R extends Route = Route> = {
  route: R; places: Places; stopCount: number; stage: number; guide: Guide; position: Position | null; confirmedAt: number[]; say: { text: string } | null;
  off: Off; gps: boolean; stray: boolean; searching: boolean; searches: number; reroutedAt: number; movedAt: number;
};
export type TripAction<R extends Route = Route> =
  | { type: 'move'; position: Position; now?: number }
  | { type: 'tick' }
  | { type: 'stray'; on: boolean }
  | { type: 'restart'; gps: boolean }
  | { type: 'search'; now: number }
  | { type: 'reroute'; route: R; id: number; now: number }
  | { type: 'confirm'; leg: number; at: number };

const DOUBLE_TAP_MS = 1000;
export const MAX_AGE_MS = 5000;
export const QUIET_MS = 15_000;
export const SEARCHING = '경로를 다시 찾고 있어요';
const STEP_METERS = 40 / 3.6;

const legCount = (route: Route) => route.maneuvers.filter((m) => m.type === 'arrive').length;

export const startTrip = <R extends Route>(route: R, stopCount = legCount(route) - 1, places: Places = {}): TripState<R> => ({
  route, places, stopCount, stage: 0, guide: startGuide(), position: null, confirmedAt: [], say: null,
  off: startOff, gps: true, stray: false, searching: false, searches: 0, reroutedAt: -Infinity, movedAt: -Infinity,
});

export function simulate({ route, guide, position, stray }: TripState): Position {
  const along = Math.min(legEnd(route.maneuvers, guide.legIndex), guide.along + STEP_METERS);
  const point = stray ? strayFrom(route, along, guide.along, guide.legIndex) : pointAt(route, along);
  return { ...point, accuracy: 5, time: (position?.time ?? 0) + 1000 };
}

export function tripReducer<R extends Route>(state: TripState<R>, action: TripAction<R>): TripState<R> {
  const { route, stage, guide, confirmedAt } = state;
  const recount = { since: null, last: state.off.last };
  const kept = state.say?.text === SEARCHING ? null : state.say;
  if (stage > state.stopCount) return state;
  if (action.type === 'search') {
    if (state.searching || !isLost(state) || action.now - state.reroutedAt < QUIET_MS) return state;
    return { ...state, searching: true, searches: state.searches + 1, say: { text: SEARCHING } };
  }
  if (action.type === 'reroute') {
    if (!state.searching || action.id !== state.searches) return state;
    const along = state.position ? snapToRoute(action.route, state.position, 0, 0, true).along : 0;
    return {
      ...state, route: action.route, guide: { ...startGuide(), along }, say: null,
      off: recount, stray: false, searching: false, reroutedAt: action.now,
    };
  }
  if (action.type === 'stray') {
    if (action.on || !state.stray) return { ...state, stray: action.on };
    const position = state.position && { ...state.position, ...pointAt(route, guide.along) };
    return { ...state, stray: false, position, off: recount, searching: false, say: kept };
  }
  if (action.type === 'restart') return { ...state, gps: action.gps, off: action.gps === state.gps ? recount : startOff, searching: false, say: kept };
  if (action.type === 'tick') return tripReducer(state, { type: 'move', position: simulate(state) });
  if (action.type === 'move') {
    const { time } = action.position;
    if (action.now !== undefined && action.now < state.movedAt - MAX_AGE_MS) {
      return tripReducer({ ...state, off: startOff, movedAt: action.now, reroutedAt: Math.min(state.reroutedAt, action.now) }, action);
    }
    const movedAt = action.now ?? state.movedAt;
    if (action.now !== undefined && action.now - time > MAX_AGE_MS) return state;
    if (state.off.last !== null && time < state.off.last) return state;
    const moved = moveGuide(guide, route, action.position, state.places);
    if (moved.offMeters === undefined) return state;
    const arrived = hasArrived(route.maneuvers, moved.guide.along, guide.legIndex);
    const off = trackOff(state.off, arrived ? 0 : moved.offMeters, time);
    if (state.searching && off.since !== null) return { ...state, position: action.position, off, movedAt };
    return {
      ...state, guide: moved.guide, position: action.position, say: moved.announce ? { text: moved.announce } : kept,
      off, searching: false, movedAt,
    };
  }
  if (action.leg !== stage || Math.abs(action.at - (confirmedAt.at(-1) ?? -Infinity)) < DOUBLE_TAP_MS) return state;
  return {
    ...state, stage: stage + 1, guide: advanceLeg(guide, route), confirmedAt: [...confirmedAt, action.at], say: null,
    off: recount, searching: false,
  };
}

type Points = { pickup: LatLng; stops: (LatLng & { stop_id: string })[] };
const point = (point_id: string, { lat, lng }: LatLng) => ({ point_id, lat, lng });

export function routeBody({ pickup, stops }: Points, stage: number, from: LatLng & { heading?: number | null }) {
  const points = [point('pickup', pickup), ...stops.map((stop) => point(stop.stop_id, stop))].slice(stage);
  const heading = from.heading ?? null;
  return {
    depart_at: new Date().toISOString(),
    origin: { ...point('start', from), ...(heading === null ? {} : { heading_degrees: Math.round(heading) }) },
    waypoints: points.slice(0, -1), destination: points[points.length - 1],
  };
}

export const isLost = ({ off }: TripState) => isOff(off);

export function tripLine({ route, stage, guide }: TripState) {
  if (!stage) return sliceRoute(route, 0, legEnd(route.maneuvers, 0));
  const from = stage === guide.legIndex ? legStart(route.maneuvers, 1) : 0;
  return sliceRoute(route, from, legEnd(route.maneuvers, legCount(route) - 1));
}

export function arrivalTime(legs: Leg[], maneuvers: Maneuver[], along: number, legIndex: number, until: number, now: number) {
  const left = Math.max(0, legEnd(maneuvers, legIndex) - along);
  const current = legs[legIndex].distance_meters ? (legs[legIndex].duration_seconds * left) / legs[legIndex].distance_meters : 0;
  const later = legs.slice(legIndex + 1, until + 1).reduce((sum, leg) => sum + leg.duration_seconds, 0);
  return now + (current + later) * 1000;
}
