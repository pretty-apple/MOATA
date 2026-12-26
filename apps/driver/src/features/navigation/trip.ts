import { advanceLeg, legEnd, legStart, moveGuide, pointAt, sliceRoute, startGuide, type Guide, type Maneuver, type Position, type Route } from './guide.ts';

export type Leg = { distance_meters: number; duration_seconds: number };
export type TripState<R extends Route = Route> = {
  route: R; stopCount: number; stage: number; guide: Guide; position: Position | null; confirmedAt: number[]; say: { text: string } | null;
};
export type TripAction<R extends Route = Route> =
  | { type: 'move'; position: Position }
  | { type: 'tick' }
  | { type: 'reroute'; route: R }
  | { type: 'confirm'; leg: number; at: number };

const DOUBLE_TAP_MS = 1000;
const STEP_METERS = 40 / 3.6;

const legCount = (route: Route) => route.maneuvers.filter((m) => m.type === 'arrive').length;

export const startTrip = <R extends Route>(route: R, stopCount = legCount(route) - 1): TripState<R> =>
  ({ route, stopCount, stage: 0, guide: startGuide(), position: null, confirmedAt: [], say: null });

export function simulate({ route, guide, position }: TripState): Position {
  const along = Math.min(legEnd(route.maneuvers, guide.legIndex), guide.along + STEP_METERS);
  return { ...pointAt(route, along), accuracy: 5, time: (position?.time ?? 0) + 1000 };
}

export function tripReducer<R extends Route>(state: TripState<R>, action: TripAction<R>): TripState<R> {
  const { route, stage, guide, confirmedAt } = state;
  if (stage > state.stopCount) return state;
  if (action.type === 'reroute') return { ...state, route: action.route, guide: startGuide(), say: null };
  if (action.type === 'tick') return tripReducer(state, { type: 'move', position: simulate(state) });
  if (action.type === 'move') {
    const moved = moveGuide(guide, route, action.position);
    if (moved.guide === guide) return state;
    return { ...state, guide: moved.guide, position: action.position, say: moved.announce ? { text: moved.announce } : state.say };
  }
  if (action.leg !== stage || action.at - (confirmedAt.at(-1) ?? -Infinity) < DOUBLE_TAP_MS) return state;
  return { ...state, stage: stage + 1, guide: advanceLeg(guide, route), confirmedAt: [...confirmedAt, action.at], say: null };
}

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
