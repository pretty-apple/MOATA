import type { Plan, PlanState, Viewer } from './api';

export type NextConditions = { routePlanId: string };
export type Ride = {
  detourLimitMinutes?: number; // P04에서 고른 값. 경로를 만들 때 먼저 골라 둔다
  isLimitFixed?: boolean;
  // 호출부가 보관한 출발지·목적지와 조건에 이 값을 덮어쓴 후 confirmHref를 호출한다. route는 방금 다시 읽은 경로다.
  // false를 돌려주면 넘어가지 않은 것이라 다시 누를 수 있다
  openReview: (next: NextConditions, route: Plan) => boolean | void;
};

export function canReview(state: PlanState, viewer: Viewer) {
  const confirmation = state.plan?.confirmation;
  return viewer.isRepresentative === true && viewer.isBeforeRequest === true &&
    !state.isLoading && !state.isSending &&
    !state.error && confirmation?.mine === true && confirmation.total > 0 &&
    confirmation.confirmed === confirmation.total;
}

export function nextConditions(shown: Plan, state: PlanState, viewer: Viewer): NextConditions | null {
  const plan = state.plan;
  if (!plan || !canReview(state, viewer) ||
      shown.groupId !== plan.groupId || shown.routePlanId !== plan.routePlanId || shown.version !== plan.version) return null;
  return { routePlanId: plan.routePlanId };
}
