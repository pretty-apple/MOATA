import { failureOf } from '../pool/state.ts';
import type { Card } from './api';
import {
  dropReview, forget, isClosed, pendingOf, readConfirm, rejectReview, setSent, type PartyCheck, type Review, type RideFlow, type Sent, type Ticket,
} from './conditions.ts';
import type { CreatedCall, RideConditions, RidePlan } from './handoff';

export const ON_SITE = 'ON_SITE';

export function pickMethod(picked: string, cards: Card[] | null): string {
  if (picked === ON_SITE || !cards) return picked;
  return (cards.find((card) => card.method_id === picked) ?? cards.find((card) => card.is_default) ?? cards[0])?.method_id ?? ON_SITE;
}

export const payableMethod = (methodId: string, readyInMinutes: number) => (methodId === ON_SITE && readyInMinutes ? '' : methodId);

/**
 * POST /customer/calls의 본문. 같은 신청이면 글자까지 같아야 같은 Idempotency-Key를 다시 쓴다. 없는 선택값은 JSON에서 빠진다.
 * 일행끼리만 타면 다른 팀과 맞출 조건을 보내지 않는다. 우회 한도는 일행이 확인한 경로에 저장된 값을 서버가 쓴다.
 */
export function callBody({ origin, destination, pickupZone }: RidePlan, conditions: RideConditions, methodId: string, readyAt: string) {
  const isPartyOnly = conditions.mode === 'PARTY_ONLY';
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
    gender_rule: isPartyOnly ? undefined : conditions.genderRule,
    walk_limit_minutes: conditions.walkLimitMinutes,
    wait_limit_minutes: conditions.waitLimitMinutes,
    detour_limit_minutes: isPartyOnly ? undefined : conditions.detourLimitMinutes,
    max_size: isPartyOnly ? undefined : conditions.maxSize,
    payment_type: methodId === ON_SITE ? ('ON_SITE' as const) : ('CARD' as const),
    method_id: methodId === ON_SITE ? undefined : methodId,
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

/** 성공이라는 답에도 호출 번호와 버전이 온전해야 접수된 것으로 본다. 0도 올바른 버전이다. */
export function createdCall(call: { call_id: string; state_version: number }): CreatedCall {
  const isRight = typeof call?.call_id === 'string' && !!call.call_id.trim() && Number.isSafeInteger(call.state_version) && call.state_version >= 0;
  if (!isRight) throw new Error('접수된 호출을 확인할 수 없는 답이다');
  return { callId: call.call_id, stateVersion: call.state_version };
}

/** 토큰을 갱신하는 사이 canResend가 막아 앱이 다시 보내지 않았다. 상태는 409지만 서버의 거절이 아니다. */
export const isNotResent = (e: unknown) => e instanceof Error && 'code' in e && e.code === 'NOT_RESENT';

/** 서버가 이 키의 신청을 보고 거절했다. 401은 키를 보기 전의 답이고, 408·429와 나머지는 접수됐는지 알 수 없다. */
const isRejected = (e: unknown) => isRefused(e) && !isNotResent(e) && ![401, 408, 429].includes(statusOf(e));

/**
 * 화면에 머문 한 번의 방문. enter는 포커스를 받을 때 부르고, 돌려받은 함수는 떠날 때 부른다.
 * press는 버튼을 누를 때 부른다. 돌려받은 함수는 그때부터 한 번도 떠나지 않았을 때만 참이다. 떠났다가 돌아왔어도 거짓이다.
 */
export function createVisit() {
  let now: object | null = null;
  return {
    enter() {
      const mine = {};
      now = mine;
      return () => {
        if (now === mine) now = null;
      };
    },
    press() {
      const mine = now;
      return () => mine !== null && now === mine;
    },
  };
}

/** P07에서 신청을 누르고 다시 확인한 뒤에 만든다. now는 준비 시각을 셀 기준이다. */
export const newTicket = (review: Review, methodId: string, key: string, now: number): Ticket => ({
  ...review, key, body: callBody(review.plan, review.conditions, methodId, readyAtOf(review.conditions.readyInMinutes, now)),
});

/**
 * 일행끼리 타기의 신청. createApply와 달리 400이어도 새 시각으로 저절로 다시 보내지 않는다. 다시 확인하지 않은 경로로 신청하게 되기 때문이다.
 *
 * 결과는 flow.sent에 남기고 화면은 그것을 구독한다. 보낸 화면을 떠났다가 새로 열어도 같은 상태를 본다. 보내는 동안에는 어느 화면도 더 보내지
 * 못하고, 결과를 모르면 그 신청만 다시 보낼 수 있다. 로그인이 바뀌어 flow를 비웠으면 늦은 답은 아무것도 쓰지 않는다.
 *
 * 401이면 공유 API가 토큰을 갱신하고 같은 본문과 키로 한 번 더 보낸다. 그사이 이 신청이나 P06의 확인이 바뀌었거나 누른 화면을 떠났으면
 * 보내지 않는다. 먼저 보낸 적이 있는 신청일 수 있어 거절로 보지 않고 결과를 모르는 채로 남긴다.
 */
export async function sendTicket(flow: RideFlow, ticket: Ticket, send: SendCall, isHere: () => boolean = () => true): Promise<CreatedCall> {
  if (isClosed(ticket)) throw new Error('이미 결과가 정해진 신청이다');
  if (flow.sent?.kind === 'SENDING') throw new Error('신청을 보내고 있다');
  if ((pendingOf(flow) ?? ticket) !== ticket) throw new Error('먼저 보낸 신청의 결과를 모른다');
  const sending: Sent = { kind: 'SENDING', ticket };
  setSent(flow, sending);
  const { review } = flow;
  const isMine = () => flow.sent === sending;
  try {
    const call = createdCall(await send(ticket.body, ticket.key, () => isMine() && flow.review === review && isHere()));
    if (isMine()) setSent(flow, { kind: 'ACCEPTED', ticket, call });
    return call;
  } catch (e) {
    if (isMine()) {
      const message = isNotResent(e) ? '화면이나 경로가 바뀌어 신청을 다시 보내지 않았어요.' : failureOf(e).message;
      const recovery = recoveryOf(e);
      if (!isRejected(e)) setSent(flow, { kind: 'UNKNOWN', ticket, message });
      else {
        rejectReview(flow, ticket, recovery === 'ROUTE'); // 다시 읽은 경로가 같아 보여도 P06에서 새로 확인한 뒤에만 신청한다
        setSent(flow, { kind: 'REJECTED', ticket, recovery, message });
      }
    }
    throw e;
  }
}
type SendCall = (body: CallBody, key: string, canResend: () => boolean) => Promise<{ call_id: string; state_version: number }>;

// 서버가 준비 시각을 봐주는 범위(calls/create.py의 READY_DELAY, READY_AHEAD)와 같다.
// 서버는 0, 5, 10분 가운데 맞는 것을 고르므로 5분 뒤로 신청한 본문이 5분 늦게 닿으면 "지금"으로 접수된다. 처음 고른 분에 맞을 때만 다시 보낸다
const READY_DELAY = 10_000;
const READY_AHEAD = 3_000;
function isOnTime({ body, conditions }: Ticket, now: number) {
  const late = now - (Date.parse(body.ready_at) - conditions.readyInMinutes * 60_000);
  return late >= -READY_AHEAD && late <= READY_DELAY;
}

/**
 * 결과를 모르는 신청을 서버에서 확인한다. 보내지는 않는다. 읽지 못하면 던지고 신청을 그대로 남긴다. 그동안에는 새 키를 만들 수 없다.
 *
 * 접수되면 일행은 내 일행 조회에서 사라지고 진행 중인 호출이 생긴다. 그래서 일행이 남아 있으면 접수되지 않은 것이다. 그때는 확인한 경로의 번호와
 * 버전, 모두의 확인, 대표, 구성, 위치가 그대로인지 본다. 본문에는 버전이 없어 서버는 같은 번호의 새 버전을 가려 주지 못한다.
 * 일행도 호출도 없으면 접수된 뒤 끝났을 수 있어 남긴다. 그 신청을 다시 보내면 처음 답을 받거나 거절될 뿐 새로 접수되지 않는다.
 *
 * now는 읽은 뒤에 부른다. 휴대폰이 잠든 동안 멈춘 시계가 그 답으로 맞춰진다. 확인할 신청이 없거나 읽는 사이 상태가 바뀌었으면 null이다.
 * 읽는 사이 P06에서 새로 확인했어도 null이다. 그 확인보다 앞선 답이라 아무것도 쓰지 않고, 새로 열린 P07의 조회가 정한다.
 */
export async function recover(api: Parameters<typeof readConfirm>[0], flow: RideFlow, now: () => number): Promise<PartyCheck | null> {
  const { sent: asked, review } = flow;
  if (asked?.kind !== 'UNKNOWN') return null;
  const { ticket } = asked;
  const check = await readConfirm(api, ticket);
  if (flow.sent !== asked || flow.review !== review) return null;
  if (check.kind === 'CALL') forget(flow, asked);
  else if (check.kind === 'READY') {
    if (!isOnTime(ticket, now())) setSent(flow, { kind: 'EXPIRED', ticket });
  } else if (check.kind !== 'NONE' && check.kind !== 'UNSURE') {
    dropReview(flow, ticket);
    setSent(flow, null);
  }
  return check;
}

/**
 * "같은 신청 다시 보내기". 먼저 확인하고, 처음 본문과 키가 아직 그대로 맞을 때만 보낸다. 보내지 않았으면 null이다.
 * 확인하거나 토큰을 갱신하는 사이 누른 화면을 떠났으면 보내지 않는다. 신청은 남아 있어 다시 들어온 화면에서 보낼 수 있다.
 */
export async function resend(
  api: Parameters<typeof readConfirm>[0], flow: RideFlow, send: SendCall, now: () => number, isHere: () => boolean = () => true,
): Promise<CreatedCall | null> {
  const { sent: asked, review } = flow;
  const check = await recover(api, flow, now);
  // recover가 끝나고 여기로 돌아오는 사이에도 P06의 확인이 끼어들 수 있어 다시 견준다. 여기부터 보낼 때까지는 기다리지 않는다
  if (asked?.kind !== 'UNKNOWN' || flow.sent !== asked || flow.review !== review || !isHere()) return null;
  const { ticket } = asked;
  // 일행이 남아 있으면 새로 접수될 수 있으므로 마지막으로 확인한 버전의 신청만 보낸다. 일행이 없으면 처음 답을 받거나 거절될 뿐이다
  const isLatest = !review || JSON.stringify(review.checked) === JSON.stringify(ticket.checked);
  if (check?.kind !== 'NONE' && !(check?.kind === 'READY' && isLatest)) return null;
  return sendTicket(flow, ticket, send, isHere);
}

export type Recovery = 'ROUTE' | 'CONDITIONS' | 'CARD' | 'CALL' | 'UNPAID';
const RECOVERY: Record<string, Recovery> = {
  ROUTE_VERSION_CONFLICT: 'ROUTE', INVALID_CALL_CONDITION: 'CONDITIONS', PAYMENT_METHOD_NOT_FOUND: 'CARD', ACTIVE_CALL_EXISTS: 'CALL', UNPAID_SHARE_EXISTS: 'UNPAID',
};
/** 거절된 신청을 어디서 고칠지. 모르면 null이고 서버의 말만 보여 준다. */
export const recoveryOf = (e: unknown): Recovery | null => (e instanceof Error && 'code' in e ? (RECOVERY[String(e.code)] ?? null) : null);
