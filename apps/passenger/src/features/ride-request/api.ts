import { ApiError } from '@moata/shared';

import { api } from '../auth/api';
import type { buildCallNow } from '../reservation/follow-up';
import type { callBody } from './call';
import { createFlows } from './conditions';
import type { Place, RideConditions, RideRoute } from './handoff';
import type { Zone, ZoneEstimate } from './zones';

export type FoundPlace = Place & { is_in_service_area: boolean };
export type RouteEstimate = {
  distance_meters: number;
  duration_seconds: number;
  polyline: string;
  options: { mode: 'SOLO'; taxi_type: 'MEDIUM' | 'LARGE' | 'DELUXE'; fare_estimate_krw: number | null; wait_seconds: number | null }[];
};
export type PoolEstimate = {
  solo_fare_estimate_krw: number | null;
  options: { mode: Exclude<RideConditions['mode'], 'SOLO'>; min_fare_estimate_krw: number | null; max_saving_krw: number | null; wait_seconds: number | null; duration_seconds: number | null }[];
  delay_notice: { is_delayed: boolean; reason: string | null; wait_min_seconds: number; wait_max_seconds: number } | null;
};
export type Card = { method_id: string; card_company: string; last_four: string; is_default: boolean };

/** 승차장을 볼 행사장. 앱이 행사장을 찾는 API가 명세에 없어서 빌드할 때 정한다. */
const EVENT_VENUE_ID = process.env.EXPO_PUBLIC_EVENT_VENUE_ID ?? '';

export const messageOf = (e: unknown) => (e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.');

/** P04~P07이 화면보다 오래 들고 있을 것. 로그인이 바뀌면 이 화면들이 열려 있지 않아도 바로 비운다. */
export const rideFlow = createFlows(api.getSession);
api.subscribe(() => void rideFlow(api.getSession()));

type Send = typeof api.request;

/** 아직 없는 주소는 서버가 영어로 "Not Found"라고 답한다. 화면에 그대로 보이지 않게 바꾼다. */
const readable = (send: Send): Send => async (...args) => {
  try {
    return await send(...args);
  } catch (e) {
    throw e instanceof ApiError && e.code === 'NOT_FOUND' ? new ApiError(e.status, e.code, '아직 준비 중인 기능이에요.') : e;
  }
};
const request = readable(api.request);

/** 아래 함수의 마지막 인자로 넘기면 이 로그인으로만 보내고, 로그인이 바뀐 뒤에 온 답은 버린다. */
export const inSession = (session: number): Send => readable(api.inSession(session));

const query = (values: Record<string, string | number>) => Object.entries(values).map(([name, value]) => `${name}=${encodeURIComponent(value)}`).join('&');
const ends = ({ origin, destination }: RideRoute) => ({ origin_lat: origin.lat, origin_lng: origin.lng, dest_lat: destination.lat, dest_lng: destination.lng });

function venue(): string {
  if (!EVENT_VENUE_ID) throw new ApiError(0, 'NO_EVENT_VENUE', '행사장이 정해지지 않아 승차장을 볼 수 없어요.');
  return EVENT_VENUE_ID;
}

export const listPlaces = async (by: { query: string } | { lat: number; lng: number }) => (await request<{ items: FoundPlace[] }>('GET', `/customer/places?${query(by)}`)).items;

export const listPickupZones = async () => request<{ measured_at: string | null; zones: Zone[] }>('GET', `/customer/pickup-zones?${query({ event_venue_id: venue() })}`);

export const listZoneEstimates = async ({ lat, lng }: Place, send = request) =>
  send<{ recommended_zone_id: string | null; items: ZoneEstimate[] }>('GET', `/customer/pickup-zones/estimates?${query({ event_venue_id: venue(), lat, lng })}`);

export const getRouteEstimate = (route: RideRoute) => request<RouteEstimate>('GET', `/customer/route-estimates?${query(ends(route))}`);

export const getPoolEstimate = (route: RideRoute, passengerCount: number, taxiType?: RideConditions['taxiType'], send = request) =>
  send<PoolEstimate>('GET', `/customer/pool-estimates?${query({ ...ends(route), passenger_count: passengerCount, ...(taxiType && { taxi_type: taxiType }) })}`);

export const listCards = async (send = request) => (await send<{ items: Card[] }>('GET', '/customer/payment-methods')).items;

/**
 * canResend는 401로 토큰을 갱신한 뒤 다시 보내기 직전에 불린다. false면 보내지 않고 NOT_RESENT를 던진다.
 * reservation_id는 실패한 예약을 이어 불렀을 때만 온다. 재예약이 먼저였으면 그 예약의 번호다.
 */
export const createCall = (body: ReturnType<typeof callBody> | ReturnType<typeof buildCallNow>, idempotencyKey: string, send = request, canResend?: () => boolean) =>
  send<{ call_id: string; state_version: number; reservation_id?: string | null }>('POST', '/customer/calls', { body, idempotencyKey, canResend });
