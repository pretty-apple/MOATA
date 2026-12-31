import { ApiError, type Api } from '@moata/shared/src/api.ts';
import { koreaTime } from '@moata/shared/src/format.ts';

import type { LatLng, Pin } from './map-props.ts';
import { arrivalOf, boardedCount, ridingTitle, stopTime, type Ride, type Stop } from './ride.ts';

type RouteStop = { sequence: number; owner: 'ME' | 'PARTY' | 'OTHER'; name: string | null; lat: number | null; lng: number | null; arrive_at: string | null };
export type Route = {
  trip_id: string;
  vehicle_location: (LatLng & { recorded_at: string }) | null;
  stops: RouteStop[];
  my_dropoff: { sequence: number; remaining_distance_meters: number | null; remaining_seconds: number | null };
  polyline: LatLng[];
};
export type RouteState = { route: Route | null; isFailed: boolean; isStale: boolean; isDenied: boolean; fit: number; trail: LatLng[][] };
type Shown = Pick<RouteState, 'route' | 'isStale'>;

const EVERY_MS = 10_000;
const FRESH_MS = 60_000;
const GAP_MS = 45_000;
const OWNER = { ME: '내 하차지 · ', PARTY: '우리 일행 · ', OTHER: '' };
const DENIED = [403, 404, 409];

type Options = { request: Api['request']; getTripId: () => string | null; recheck: () => Promise<unknown>; tick: () => number };

export function createRoute({ request, getTripId, recheck, tick }: Options) {
  const listeners = new Set<() => void>();
  let state: RouteState = { route: null, isFailed: false, isStale: false, isDenied: false, fit: 0, trail: [] };
  let tripId: string | null = null;
  let isShown = false;
  let turn = 0;
  let isReading = false;
  let isWaiting = false;
  let blockedUntil = -Infinity;
  let denials = 0;
  let readAt = { tick: 0, date: 0 };
  let trailedAt = -Infinity;
  let fitted = { places: '', hasLine: false };
  let timer: ReturnType<typeof setTimeout> | undefined;
  let staleTimer: ReturnType<typeof setTimeout> | undefined;

  const set = (patch: Partial<RouteState>) => {
    state = { ...state, ...patch };
    listeners.forEach((notify) => notify());
  };

  const plan = (wait: number, isUrgent = false) => {
    clearTimeout(timer);
    timer = setTimeout(() => void read(isUrgent), wait);
  };

  const expire = (wait: number) => {
    clearTimeout(staleTimer);
    staleTimer = setTimeout(() => set({ isStale: true }), wait);
  };

  function clear(isDenied = false) {
    clearTimeout(staleTimer);
    fitted = { places: '', hasLine: false };
    trailedAt = -Infinity;
    if (state.route || state.isFailed || state.isStale || state.isDenied !== isDenied) set({ route: null, isFailed: false, isStale: false, isDenied, trail: [] });
  }

  function follow(car: Route['vehicle_location']): LatLng[][] {
    const at = car ? Date.parse(car.recorded_at) : NaN;
    if (!car || !(at > trailedAt)) return state.trail;
    const isJoined = at - trailedAt <= GAP_MS;
    trailedAt = at;
    const point = { lat: car.lat, lng: car.lng };
    return isJoined ? [...state.trail.slice(0, -1), [...state.trail[state.trail.length - 1], point]] : [...state.trail, [point]];
  }

  function apply(route: Route) {
    const places = JSON.stringify(route.stops.map(({ sequence, lat, lng }) => [sequence, lat, lng]));
    const isSamePlaces = places === fitted.places;
    const hasLine = route.polyline.length > 1;
    const needsFit = !isSamePlaces || (hasLine && !fitted.hasLine);
    fitted = { places, hasLine: hasLine || (isSamePlaces && fitted.hasLine) };
    readAt = { tick: tick(), date: Date.now() };
    expire(FRESH_MS);
    set({ route, isFailed: false, isStale: false, isDenied: false, fit: state.fit + (needsFit ? 1 : 0), trail: follow(route.vehicle_location) });
  }

  async function read(isUrgent: boolean): Promise<void> {
    const asked = tripId;
    if (!asked || !isShown || getTripId() !== asked) return;
    plan(EVERY_MS);
    if (isReading) {
      isWaiting ||= isUrgent;
      return;
    }
    const mine = turn;
    const isCurrent = () => mine === turn && getTripId() === asked;
    isReading = true;
    try {
      const route = await request<Route>('GET', `/customer/trips/${encodeURIComponent(asked)}/route`);
      if (!isCurrent()) return;
      if (route.trip_id === asked) apply(route);
      else set({ isFailed: true });
    } catch (e) {
      if (!isCurrent()) return;
      if (e instanceof ApiError && DENIED.includes(e.status)) {
        blockedUntil = tick() + EVERY_MS;
        clear(true);
        const denial = ++denials;
        recheck().then(() => void (denial === denials && state.isDenied && set({ isDenied: false })), () => {});
      } else set({ isFailed: true });
    } finally {
      isReading = false;
      if (isWaiting) {
        isWaiting = false;
        void read(true);
      }
    }
  }

  const stop = () => {
    turn++;
    isWaiting = false;
    clearTimeout(timer);
    clearTimeout(staleTimer);
  };

  return {
    get: () => state,
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
    follow() {
      const next = getTripId();
      if (next === tripId) return;
      stop();
      tripId = next;
      clear();
      const wait = blockedUntil - tick();
      if (!next || !isShown) return;
      if (wait > 0) plan(wait, true);
      else void read(true);
    },
    show(next: boolean) {
      if (next === isShown) return;
      isShown = next;
      stop();
      if (!next) return;
      if (state.route && !state.isStale) {
        const left = FRESH_MS - Math.max(tick() - readAt.tick, Date.now() - readAt.date);
        if (left > 0) expire(left);
        else set({ isStale: true });
      }
      void read(true);
    },
  };
}

const distance = (meters: number) => (Math.round(meters) < 1000 ? `${Math.round(meters)}m` : `${(meters / 1000).toFixed(1)}km`);
const minutes = (seconds: number) => (seconds < 60 ? '1분 미만' : `${Math.ceil(seconds / 60)}분`);

export function remainingText({ route, isStale }: Shown): string {
  const { remaining_distance_meters: meters, remaining_seconds: seconds } = route?.my_dropoff ?? { remaining_distance_meters: null, remaining_seconds: null };
  return isStale || meters === null || seconds === null ? '남은 거리와 시간을 확인하고 있어요' : `내 하차까지 ${distance(meters)} · ${minutes(seconds)} 남음`;
}

export const isRouteVisible = (isFocused: boolean, appState: string | null | undefined, panel: string | null) => isFocused && appState === 'active' && !panel;

export const ridingNote = (shown: Shown, ride: Ride) => `${remainingText(shown)}\n지금 ${boardedCount(ride)}명이 타고 있어요.`;

export function routeTitle({ route, isDenied }: Pick<RouteState, 'route' | 'isDenied'>, stops: Stop[]): string {
  const mine = route?.stops.find((stop) => stop.owner === 'ME');
  return ridingTitle(mine?.name ? [{ sequence: mine.sequence, name: mine.name, eta: null }] : isDenied ? [] : stops);
}

export function stopLines({ route, isStale, isDenied }: Omit<RouteState, 'isFailed' | 'fit' | 'trail'>, stops: Stop[], now: number) {
  if (!route) return (isDenied ? [] : stops).map((stop, i) => ({ key: stop.sequence, mark: `${i + 1}`, title: stop.name, sub: stopTime(stop.eta, now), time: arrivalOf(stop.eta, now), isMine: false }));
  return route.stops.map(({ sequence, owner, name, arrive_at }, i) => ({
    key: sequence, mark: `${i + 1}`, title: owner === 'OTHER' ? '다른 일행 하차' : (name ?? '하차지'), sub: `${OWNER[owner]}${stopTime(isStale ? null : arrive_at, now)}`,
    time: arrivalOf(isStale ? null : arrive_at, now), isMine: owner === 'ME',
  }));
}

export const pinsOf = ({ stops }: Route): Pin[] =>
  stops.flatMap(({ owner, name, lat, lng }, i) => (owner === 'OTHER' || lat === null || lng === null ? [] : [{ lat, lng, name: name ?? '하차지', order: i + 1, isMine: owner === 'ME' }]));

export function carNotice(route: Route | null, now: number): string {
  const at = route?.vehicle_location?.recorded_at;
  if (!at) return '택시 위치를 확인하고 있어요';
  return now - Date.parse(at) > FRESH_MS ? `${koreaTime(at)}에 확인한 택시 위치예요` : '';
}
