import type { Plan, PlanState, Viewer } from './api';

export const READY_MINUTES = [0, 5, 10] as const;
export type ReadyMinutes = (typeof READY_MINUTES)[number];

// URL로 복원한 경우에만 문자열도 허용한다. 누락과 '지금'은 구분한다.
export function parseReadyMinutes(value: unknown): ReadyMinutes | undefined {
  return READY_MINUTES.find(minutes => value === minutes || value === String(minutes));
}

// P04와 409 복귀 시 공통. 시각과 지난 경로 ID는 P06에 전달하지 않는다.
type Conditions = { readyInMinutes?: unknown; readyAt?: unknown; ready_at?: unknown; routePlanId?: unknown; route_plan_id?: unknown };
export function readyConditions<T extends object>(conditions: T & Conditions, value: unknown) {
  const readyInMinutes = parseReadyMinutes(value);
  if (readyInMinutes === undefined) throw new Error('출발 가능 시간을 선택해 주세요.');
  const { readyAt, ready_at, routePlanId, route_plan_id, ...rest } = conditions;
  return { ...rest, readyInMinutes };
}

export type NextConditions = { readyInMinutes: ReadyMinutes; routePlanId: string };
export type Ride = {
  readyInMinutes: ReadyMinutes;
  detourLimitMinutes?: number; // P04에서 고른 값. 경로를 만들 때 먼저 골라 둔다
  // 호출부가 보관한 출발지·목적지와 조건에 이 두 값을 덮어쓴 후 confirmHref를 호출한다. route는 방금 다시 읽은 경로다.
  // false를 돌려주면 넘어가지 않은 것이라 다시 누를 수 있다
  openReview: (next: NextConditions, route: Plan) => boolean | void;
};

export function canReview(state: PlanState, viewer: Viewer, readyInMinutes: unknown) {
  const confirmation = state.plan?.confirmation;
  return viewer.isRepresentative === true && viewer.isBeforeRequest === true &&
    parseReadyMinutes(readyInMinutes) !== undefined && !state.isLoading && !state.isSending &&
    !state.error && confirmation?.mine === true && confirmation.total > 0 &&
    confirmation.confirmed === confirmation.total;
}

export function nextConditions(shown: Plan, state: PlanState, viewer: Viewer, value: unknown): NextConditions | null {
  const readyInMinutes = parseReadyMinutes(value);
  const plan = state.plan;
  if (readyInMinutes === undefined || !plan || !canReview(state, viewer, readyInMinutes) ||
      shown.groupId !== plan.groupId || shown.routePlanId !== plan.routePlanId || shown.version !== plan.version) return null;
  return { readyInMinutes, routePlanId: plan.routePlanId };
}
