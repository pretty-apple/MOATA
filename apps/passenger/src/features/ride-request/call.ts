import type { CreatedCall, RideConditions, RidePlan } from './handoff';

/** POST /customer/calls의 본문. 같은 신청이면 글자까지 같아야 같은 Idempotency-Key를 다시 쓴다. 없는 선택값은 JSON에서 빠진다. */
export function callBody({ origin, destination, pickupZone }: RidePlan, conditions: RideConditions, methodId: string, readyAt: string) {
  return {
    mode: conditions.mode,
    group_id: conditions.groupId,
    route_plan_id: conditions.routePlanId,
    origin,
    destination,
    preferred_zone_id: pickupZone?.pickupZoneId,
    taxi_type: conditions.taxiType,
    headcount: conditions.headcount,
    ready_at: readyAt,
    gender_rule: conditions.genderRule,
    walk_limit_minutes: conditions.walkLimitMinutes,
    wait_limit_minutes: conditions.waitLimitMinutes,
    detour_limit_minutes: conditions.detourLimitMinutes,
    max_size: conditions.maxSize,
    payment_type: 'CARD' as const,
    method_id: methodId,
  };
}

/** 초 아래는 버린다. 휴대폰 시계가 서버보다 조금 빨라도 미래 시각이 되지 않게 한다. */
const readyAtOf = (minutes: number, now: number) => new Date(Math.floor(now / 1000) * 1000 + minutes * 60_000).toISOString().replace('.000Z', 'Z');

type CallBody = ReturnType<typeof callBody>;

const statusOf = (e: unknown) => (e instanceof Error && 'status' in e ? Number(e.status) : 0);
const isRefused = (e: unknown) => statusOf(e) >= 400 && statusOf(e) < 500;

/**
 * 신청을 누를 때마다 부른다. 준비 시각은 그때 정해 build에 넘긴다.
 *
 * 답을 받지 못한 신청은 접수됐을 수도 있다. 다시 누르면 같은 본문을 보내 send가 같은 멱등키를 쓰게 한다. 서버가 거절한 신청은 접수되지
 * 않았으므로 다음에는 새 시각을 쓴다.
 */
export function createResend<B extends { ready_at: string }, T>(send: (body: B) => Promise<T>, now: () => number = Date.now) {
  let unanswered: B | null = null;

  async function post(body: B): Promise<T> {
    unanswered = body;
    try {
      const answer = await send(body);
      unanswered = null;
      return answer;
    } catch (e) {
      if (isRefused(e)) unanswered = null;
      throw e;
    }
  }

  return async (readyInMinutes: number, build: (readyAt: string) => B): Promise<T> => {
    const make = () => build(readyAtOf(readyInMinutes, now()));
    const body = make();
    if (!unanswered || JSON.stringify({ ...unanswered, ready_at: '' }) !== JSON.stringify({ ...body, ready_at: '' })) return post(body);
    try {
      return await post(unanswered);
    } catch (e) {
      // 접수된 신청이면 서버가 처음 답을 그대로 준다. 400이면 접수되지 않은 채 준비 시각이 지난 것이라 새로 신청해도 겹치지 않는다
      if (statusOf(e) !== 400) throw e;
      return post(make());
    }
  };
}

export function createApply<T>(send: (body: CallBody) => Promise<T>, now?: () => number) {
  const resend = createResend(send, now);
  return (plan: RidePlan, conditions: RideConditions, methodId: string): Promise<T> =>
    resend(conditions.readyInMinutes, (readyAt) => callBody(plan, conditions, methodId, readyAt));
}

/** 일행이 확인한 경로와 지금 경로가 다르다. 같은 내용으로 다시 보내도 계속 거절되므로 P06에서 다시 확인해야 한다. */
export const isRouteConflict = (e: unknown) => e instanceof Error && 'code' in e && e.code === 'ROUTE_VERSION_CONFLICT';

export const createdCall = (call: { call_id: string; state_version: number }): CreatedCall => ({ callId: call.call_id, stateVersion: call.state_version });
