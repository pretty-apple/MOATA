import { ApiError } from '@moata/shared/src/api.ts';

import type { Duty } from '../shift/duty.ts';

/** 운행 화면으로 들어가도 되는지 판단할 기준. 누른 때의 기사·근무와 열려는 운행이다. */
export type Entry = { driverId: string; shiftId: string; tripId: string; proposalId?: string };

type Shown = { trip_id?: unknown; proposal_id?: unknown; status?: string; trip_status?: string };

export const isDriverId = (id: unknown) => typeof id === 'string' && !!id.trim();

const isTripId = (id: unknown) => typeof id === 'string' && !!id.trim() && id !== 'demo';

/** 지금 조회한 배정이 그 기사·근무의 확정된 운행인지 본다. 조회에 실패한 상태는 믿지 않는다. */
export function canEnter(duty: Duty, { driverId, shiftId, tripId, proposalId }: Entry) {
  const { me, current, error } = duty.get();
  const trip = current?.trip as Shown | null | undefined;
  if (!duty.isOpen() || error || !isDriverId(driverId) || me?.driver_id !== driverId || me.shift?.shift_id !== shiftId || !current || !trip) return false;
  if (current.shift_id !== shiftId) return false;
  const status = trip.trip_status ?? trip.status;
  return isTripId(tripId) && trip.trip_id === tripId && (proposalId === undefined || trip.proposal_id === proposalId) &&
    ((current.duty_status === 'ASSIGNED' && status === 'ASSIGNED') || (current.duty_status === 'ON_TRIP' && status === 'IN_PROGRESS'));
}

/** 홈 카드에서 누른 운행을 다시 조회해 그대로일 때만 연다. */
export async function openTrip(duty: Duty, tripId: string, isFocused: () => boolean, open: () => void) {
  const { me } = duty.get();
  const target = { driverId: me?.driver_id ?? '', shiftId: me?.shift?.shift_id ?? '', tripId };
  const stale = () => new ApiError(409, 'STALE_TRIP', '배차 상태가 바뀌었어요. 다시 확인해 주세요.');
  await duty.sync();
  if (!canEnter(duty, target)) throw stale();
  if (!isFocused()) return; // 조회하는 동안 다른 화면으로 갔으면 끌고 오지 않는다
  // 조회와 이 줄 사이에도 취소·로그아웃이 끼어들 수 있어, 여는 것과 같은 순간에 다시 본다.
  if (!canEnter(duty, target)) throw stale();
  open();
}
