import { ApiError, type Api } from '@moata/shared/src/api.ts';
import { isUnsure } from '@moata/shared/src/respond.ts';

import { isShiftId, type Current, type Duty, type Me } from './duty.ts';

export type Preferences = { is_dispatch_notification_enabled: boolean; is_pool_dispatch_enabled: boolean };
export const preferencesPath = '/driver/me/dispatch-preferences';
export const endPath = '/driver/shifts/current/end';

export function canEnd(me: Me | null, current: Current | null) {
  return !!me?.shift && isShiftId(me.shift.shift_id) && me.shift.duty_status === 'ONLINE' &&
    current?.duty_status === 'ONLINE' && current.shift_id === me.shift.shift_id &&
    current.trip === null && current.pending_request === null;
}

type EndCommand = { driver: string; body: { shift_id: string }; key?: string; running?: Promise<void> };
// 로그인마다 Duty가 다르다. 설정 화면이 다시 열려도 미확정 요청은 유지한다.
const commands = new WeakMap<Duty, EndCommand>();
const stale = () => new ApiError(409, 'STALE_SHIFT', '근무가 바뀌었어요. 다시 확인해 주세요.');

export async function endShift(duty: Duty, request: Api['request'], shiftId: string, newKey: () => string) {
  const { me } = duty.get();
  if (!duty.isOpen() || !me?.driver_id || !shiftId || me.shift?.shift_id !== shiftId) throw stale();
  const previous = commands.get(duty);
  const command: EndCommand = previous?.driver === me.driver_id && previous.body.shift_id === shiftId
    ? previous : { driver: me.driver_id, body: { shift_id: shiftId } };
  if (command.running) return command.running;
  commands.set(duty, command);
  command.running = submitEnd(duty, request, command, newKey).finally(() => { command.running = undefined; });
  return command.running;
}

async function submitEnd(duty: Duty, request: Api['request'], command: EndCommand, newKey: () => string) {
  const { body, driver } = command;
  await duty.sync();
  const { me, current } = duty.get();
  if (!duty.isOpen() || commands.get(duty) !== command || me?.driver_id !== driver ||
      me.shift?.shift_id !== body.shift_id || !canEnd(me, current)) throw stale();

  command.key ??= newKey();
  duty.beginEnd(body.shift_id);
  let failure: unknown;
  try {
    const result = await request<{ shift_id: string; duty_status: string }>('POST', endPath, {
      body, idempotencyKey: command.key, canResend: () => false,
    });
    if (result?.shift_id !== body.shift_id || result.duty_status !== 'OFFLINE')
      throw new ApiError(0, 'INVALID_END', '종료 결과를 확인하지 못했어요. 영업 상태를 다시 확인해 주세요.');
    if (duty.get().me?.driver_id === driver) duty.confirmEnd(body.shift_id);
  } catch (error) {
    failure = error;
    // 거절된 명령의 키만 버린다. 근무가 끝났는지는 이어지는 조회로 판단한다.
    if (error instanceof ApiError && ['SHIFT_NOT_ACTIVE', 'ACTIVE_TRIP_EXISTS', 'REQUEST_PENDING'].includes(error.code))
      command.key = undefined;
  }

  if (!duty.isOpen() || commands.get(duty) !== command) return;
  await duty.sync();
  const latest = duty.get();
  if (!duty.isOpen() || commands.get(duty) !== command || latest.me?.driver_id !== driver) return;
  if (latest.me.shift?.shift_id !== body.shift_id) commands.delete(duty);
  if (latest.me.shift === null && latest.current?.duty_status === 'OFFLINE' &&
      latest.current.shift_id === null && latest.current.trip === null && latest.current.pending_request === null) return;
  if (latest.me.shift && latest.me.shift.shift_id !== body.shift_id) return;
  throw failure ?? stale();
}

export const reasons = {
  CANNOT_ARRIVE_ON_TIME: '제시간에 도착하기 어려워요',
  VEHICLE_BREAKDOWN: '차량이 고장 났어요',
  ETC: '기타',
};

type Rider = { participant_id: string; call_id: string; status: string };
type Stop = { kind: string; passengers?: Rider[]; arrive_at?: string; eta?: string | null };
export function pickupParties(stops: Stop[]) {
  const groups = new Map<string, Rider[]>();
  for (const stop of stops) {
    if (stop.kind !== 'PICKUP') continue;
    for (const rider of stop.passengers ?? []) {
      const party = groups.get(rider.call_id) ?? [];
      if (!party.some(p => p.participant_id === rider.participant_id)) party.push(rider);
      groups.set(rider.call_id, party);
    }
  }
  return [...groups].map(([call_id, passengers]) => ({ call_id, passengers }));
}

export function beforeBoarding(current: Current | null, id: string) {
  const trip = current?.trip as { trip_id?: string; status?: string; trip_status?: string; state_version?: number;
    parties?: { passengers: { status: string }[] }[]; stops?: Stop[] } | null;
  if (!id || current?.duty_status !== 'ASSIGNED' || trip?.trip_id !== id ||
      (trip.status ?? trip.trip_status) !== 'ASSIGNED') return false;
  const parties = trip.parties ?? pickupParties(trip.stops ?? []);
  return parties.length > 0 && parties.every(group => group.passengers.length > 0 &&
    group.passengers.every(p => ['WAITING', 'CHECKED_IN', 'PIN_VERIFIED', 'RECHECK'].includes(p.status)));
}

export function canCancel(current: Current | null, id: string, version: number) {
  const trip = current?.trip as { state_version?: number } | null;
  return beforeBoarding(current, id) && Number.isSafeInteger(version) && version >= 0 &&
    (trip?.state_version === undefined || trip.state_version === version);
}

const cancels = new WeakMap<Duty, Set<string>>();
export const hasSentCancel = (duty: Duty, tripId: string) => !!cancels.get(duty)?.has(tripId);

export async function sendCancel<T>(duty: Duty, tripId: string, send: () => Promise<T>): Promise<T> {
  const sent = cancels.get(duty) ?? new Set<string>();
  const wasSent = sent.has(tripId);
  cancels.set(duty, sent.add(tripId));
  try {
    return await send();
  } catch (e) {
    if (!wasSent && e instanceof ApiError && !isUnsure(e)) sent.delete(tripId);
    throw e;
  }
}

export function standingOf({ me, current, error }: { me: Me | null; current: Current | null; error: string }) {
  if (error || !me || !current) return 'UNKNOWN';
  if (me.shift?.duty_status === 'ONLINE' && current.duty_status === 'ONLINE') return 'ONLINE';
  return !me.shift && current.duty_status === 'OFFLINE' ? 'OFFLINE' : 'UNKNOWN';
}
