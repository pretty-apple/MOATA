import type { CreatedCall, RideConditions, RidePlan } from './handoff';

/** POST /customer/calls의 본문. 같은 신청이면 글자까지 같아야 같은 Idempotency-Key를 다시 쓴다. 없는 선택값은 JSON에서 빠진다. */
export function callBody({ origin, destination, pickupZone }: RidePlan, conditions: RideConditions, methodId: string) {
  return {
    mode: conditions.mode,
    group_id: conditions.groupId,
    route_plan_id: conditions.routePlanId,
    origin,
    destination,
    preferred_zone_id: pickupZone?.pickupZoneId,
    taxi_type: conditions.taxiType,
    headcount: conditions.headcount,
    ready_at: conditions.readyAt,
    gender_rule: conditions.genderRule,
    walk_limit_minutes: conditions.walkLimitMinutes,
    wait_limit_minutes: conditions.waitLimitMinutes,
    detour_limit_minutes: conditions.detourLimitMinutes,
    max_size: conditions.maxSize,
    payment_type: 'CARD' as const,
    method_id: methodId,
  };
}

export const createdCall = (call: { call_id: string; state_version: number }): CreatedCall => ({ callId: call.call_id, stateVersion: call.state_version });
