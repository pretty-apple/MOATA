import { ApiError } from '@moata/shared';

import { api } from '../auth/api';
import type { Position } from '../navigation/guide';
import type { Directions } from './guidance';
import { isFresh } from './interrupt';
import type { Interruption } from './interrupt-screen';
import { waiting, type Party, type Stop, type Trip } from './rules';

export const readTrip = (tripId: string) => api.request<Trip>('GET', `/driver/trips/${tripId}`);

export async function readRoute(tripId: string, { lat, lng, heading }: Position) {
  const route = await api.request<Directions>('POST', `/driver/trips/${tripId}/route`, { body: { lat, lng, heading_degrees: heading === null ? null : Math.round(heading) % 360 } });
  if (route.status !== 'OK') throw new ApiError(0, route.status, '경로를 찾지 못했어요');
  return route;
}

/** 위치가 없으면 기사가 확인 창에서 직접 누른 도착이다. */
export const arrive = ({ trip_id, state_version, pickup }: Trip, position: Position | null) =>
  api.request('POST', `/driver/trips/${trip_id}/arrivals`, {
    body: { state_version, bay_id: pickup?.bay_id, ...(position ? { lat: position.lat, lng: position.lng, accuracy_meters: position.accuracy } : { is_manual: true }) },
  });

const idsOf = (party: Party) => waiting(party).map((p) => p.participant_id);

export const board = ({ trip_id }: Trip, party: Party) =>
  api.request('POST', `/driver/calls/${party.callId}/boarding`, { body: { trip_id, participant_ids: idsOf(party) } });

export const markAbsent = ({ trip_id }: Trip, party: Party, isContacted: boolean) =>
  api.request('POST', `/driver/calls/${party.callId}/no-show`, { body: { trip_id, participant_ids: idsOf(party), is_contact_attempted: isContacted } });

export const start = ({ trip_id, state_version }: Trip) => api.request('POST', `/driver/trips/${trip_id}/start`, { body: { state_version } });

export const passVia = ({ trip_id }: Trip) => api.request('POST', `/driver/trips/${trip_id}/via-pass`);

type KeyOf = (value: unknown) => string;

export function alight({ trip_id }: Trip, { sequence }: Stop, { callId, members }: Party, keyOf: KeyOf) {
  const path = `/driver/calls/${callId}/alighting`;
  const body = { trip_id, stop_sequence: sequence, participant_ids: members.map((p) => p.participant_id) };
  return api.request('POST', path, { body, idempotencyKey: keyOf([path, body]) });
}

export function complete({ trip_id, state_version }: Trip, meter: number, keyOf: KeyOf) {
  const path = `/driver/trips/${trip_id}/completion`;
  const body = { state_version, meter_total_krw: meter };
  return api.request('POST', path, { body, idempotencyKey: keyOf([path, body]) });
}

export function interrupt({ trip_id, state_version }: Trip, { reason, detail, meter, position }: Interruption, keyOf: KeyOf) {
  const path = `/driver/trips/${trip_id}/interruption`;
  const body = { state_version, reason, detail: detail || null, lat: position.lat, lng: position.lng, meter_total_krw: meter };
  return api.request('POST', path, { body, idempotencyKey: keyOf([path, body]), canResend: () => isFresh(position, Date.now()) }).catch((e) => {
    throw e instanceof ApiError && e.code === 'NOT_RESENT' ? new ApiError(0, 'NO_LOCATION', '위치를 다시 확인해야 해요. 한 번 더 눌러 주세요.') : e;
  });
}
