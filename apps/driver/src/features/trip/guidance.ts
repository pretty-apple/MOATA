import { advanceLeg, legEnd, legStart, sliceRoute, snapToRoute, type Places, type Position, type Route } from '../navigation/guide.ts';
import { arrivalTime, startTrip, tripReducer, type Leg, type TripAction, type TripState } from '../navigation/trip.ts';

export type Directions = Route & { status: string; legs: (Leg & { to: string })[] };
export type Guidance = TripState<Directions> & { moves?: number };
export type GuidanceAction =
  | TripAction<Directions>
  | { type: 'route'; route: Directions; goal: string; places: Places; position: Position; moves?: number }
  | { type: 'goal'; goal: string }
  | { type: 'begin' }
  | { type: 'pause' };

export function guidanceReducer(state: Guidance | null, action: GuidanceAction): Guidance | null {
  if (action.type === 'route') {
    const moves = action.moves ?? 0;
    if (state && moves < (state.moves ?? 0)) return state;
    const begun = startTrip(action.route, undefined, action.places);
    const { along } = snapToRoute(action.route, action.position, 0, 0, true);
    return guidanceReducer({ ...begun, moves, searches: state?.searches ?? 0, position: action.position, guide: { ...begun.guide, along } }, { type: 'goal', goal: action.goal });
  }
  if (!state) return null;
  if (action.type === 'begin') return { ...state, say: null, guide: { ...state.guide, announced: [] } };
  if (action.type === 'pause') return { ...state, say: null, searching: false, guide: { ...state.guide, announced: [] } };
  if (action.type !== 'goal') return tripReducer(state, action);
  const { route, guide, off } = state;
  if (route.legs[guide.legIndex].to === action.goal || route.legs[guide.legIndex + 1]?.to !== action.goal) return state;
  return { ...state, guide: advanceLeg(guide, route), say: null, off: { since: null, last: off.last }, searching: false };
}

export function guideTo(kept: Guidance | null, goal: string, moves = 0): Guidance | null {
  if ((kept?.moves ?? 0) !== moves) return null;
  const state = guidanceReducer(kept, { type: 'goal', goal });
  return state?.route.legs[state.guide.legIndex].to === goal ? state : null;
}

export const needsRoute = (state: Guidance | null, goals: string[]) =>
  goals.length > 0 && state?.route.legs.slice(state.guide.legIndex).map((leg) => leg.to).join() !== goals.join();

/** 앞으로 갈 길. 지나온 길은 그리지 않는다. */
export function routeLine({ route, guide }: Guidance, onlyThisLeg: boolean) {
  const last = onlyThisLeg ? guide.legIndex : route.legs.length - 1;
  return sliceRoute(route, Math.max(guide.along, legStart(route.maneuvers, guide.legIndex)), legEnd(route.maneuvers, last));
}

export function secondsTo(state: Guidance | null, stopId: string | undefined): number | null {
  if (!state) return null;
  const { route, guide } = state;
  const until = route.legs.findIndex((leg, i) => i >= guide.legIndex && leg.to === stopId);
  return until < 0 ? null : arrivalTime(route.legs, route.maneuvers, guide.along, guide.legIndex, until, 0) / 1000;
}
