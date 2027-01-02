// P04 → P06 → P07의 같이 타기. 화면 없이 시험할 수 있는 판단만 둔다.
// 지금 일행과 경로는 화면을 열 때마다 서버에서 다시 읽고, 주소의 값은 그것과 맞는지 볼 때만 쓴다.
import type { Current, Mode, PartyApi, Plan, Roster } from '../party/api.ts';
import type { Preferences } from '../pool/api';
import { createPendingKey, LIMITS, OPTIONS } from '../pool/state.ts';
import type { callBody, Recovery } from './call';
import {
  confirmHref, readRideConditions, readRideRoute, type CreatedCall, type Place, type RideConditions, type RideRoute,
} from './handoff.ts';

type Params = Parameters<typeof readRideRoute>[0];

const SEATS = { PARTY_ONLY: 3, EXTERNAL_POOL: 2 }; // 나를 포함한 우리 일행
const POOL_SIZE = 3;
const SAME_POINT = 1e-6; // 도 단위. 서버가 신청을 받을 때 쓰는 기준과 같다

// 화면에 그대로 보일 말이다. status가 있어야 useLive가 문장을 바꾸지 않는다
const failed = (message: string) => Object.assign(new Error(message), { status: 0 });

// ---- 주소로 받은 값

const isRepeated = (params: Params) => Object.values(params).some(Array.isArray);

const isPlace = ({ name, address, lat, lng }: Place) =>
  !!name.trim() && name.length <= 100 && !!address.trim() && address.length <= 200 && Math.abs(lat) <= 90 && Math.abs(lng) <= 180;

const isSamePoint = (one: Place, other: Place) => Math.abs(one.lat - other.lat) < SAME_POINT && Math.abs(one.lng - other.lng) < SAME_POINT;

export function readPartyPlan(params: Params): RideRoute | null {
  const plan = isRepeated(params) ? null : readRideRoute(params);
  return plan && isPlace(plan.origin) && isPlace(plan.destination) && !isSamePoint(plan.origin, plan.destination) ? plan : null;
}

export type Choice = Required<Pick<RideConditions, 'walkLimitMinutes' | 'waitLimitMinutes' | 'detourLimitMinutes'>>;

const isChoice = ({ walkLimitMinutes: walk, waitLimitMinutes: wait, detourLimitMinutes: detour }: Pick<RideConditions, keyof Choice>) =>
  OPTIONS.wait_limit_minutes.includes(wait)
  && walk !== undefined && OPTIONS.walk_limit_minutes.includes(walk) && detour !== undefined && OPTIONS.detour_limit_minutes.includes(detour);

export function readPartyConditions(params: Params): RideConditions | null {
  const found = isRepeated(params) ? null : readRideConditions(params);
  if (!found || found.mode === 'SOLO' || found.taxiType !== 'MEDIUM' || !found.groupId || found.headcount > SEATS[found.mode] || !isChoice(found)) return null;
  const isRight = found.mode === 'PARTY_ONLY' ? found.headcount >= 2
    : found.genderRule === 'SAME_GENDER' && OPTIONS.max_size.includes(found.maxSize!) && found.maxSize! > found.headcount;
  return isRight ? found : null;
}

// ---- 이번에 고른 조건

export type Saved = Choice & { maxSize: number };

/** 저장한 적이 없으면 서버가 기본값을 채워 준다. 빠지거나 모르는 값은 앱이 대신 정하지 않고 막는다. */
export function readSaved(raw: Preferences): Saved {
  if (!raw || !LIMITS.every((name) => OPTIONS[name].includes(raw[name]!))) throw failed('기본 동승 조건을 확인할 수 없어요. 다시 불러와 주세요.');
  return {
    walkLimitMinutes: raw.walk_limit_minutes!, waitLimitMinutes: raw.wait_limit_minutes!, detourLimitMinutes: raw.detour_limit_minutes!, maxSize: raw.max_size!,
  };
}

export const choiceOf = ({ maxSize: _, ...saved }: Saved, picked: Partial<Choice>): Choice => ({ ...saved, ...picked });

export function conditionsOf({ mode, groupId, acceptedIds, isRepresentative }: Party, choice: Choice, savedSize = POOL_SIZE): RideConditions | null {
  if (!isChoice(choice)) return null;
  const common = { mode, taxiType: 'MEDIUM' as const, headcount: acceptedIds.length, groupId, ...choice };
  if (mode === 'PARTY_ONLY') return common;
  const maxSize = isRepresentative ? savedSize : POOL_SIZE;
  return maxSize > acceptedIds.length ? { ...common, genderRule: 'SAME_GENDER', maxSize } : null;
}

// ---- 지금 일행

export type Party = {
  groupId: string;
  participantId: string;
  isRepresentative: boolean;
  acceptedIds: string[];
  pendingCount: number; // 신청하면 마감되는 초대. 서버는 대표에게만 알려 준다
  readyAt: string | null;
  route: RideRoute | null; // 일행의 출발지와 내 하차지. 대표에게만 필요하다
  mode: Mode;
  routeVersion: number | null;
  unagreed: { name: string | null; isMe: boolean }[];
};
type StopKind = 'NONE' | 'ALONE' | 'MODE' | 'UNSURE' | 'CHANGED' | 'ROUTE' | 'CONSENT';
export type PartyBlock = { kind: 'CALL'; callId: string } | { kind: StopKind };
export type PartyCheck = { kind: 'READY'; party: Party } | PartyBlock;

export const STOP_TEXT: Record<StopKind, { title: string; note: string; fix: 'PARTY' | 'CONDITIONS' | 'ROUTE' }> = {
  NONE: { title: '함께 탈 일행이 아직 없어요', note: '일행을 만들고 초대한 사람이 수락하면 신청할 수 있어요. 다른 일행과 함께 타기는 초대 없이 혼자 만든 일행도 신청할 수 있어요.', fix: 'PARTY' },
  ALONE: { title: '아직 함께 탈 사람이 없어요', note: '초대한 사람이 한 명 이상 수락해야 신청할 수 있어요. 나를 포함해 3명까지 타요.', fix: 'PARTY' },
  MODE: {
    title: '지금 일행은 다른 방식으로 만들었어요', note: '일행을 만든 뒤에는 방식을 바꿀 수 없어요. 일행을 끝내고 원하는 방식으로 다시 만들어 주세요.', fix: 'PARTY',
  },
  UNSURE: {
    title: '이 일행으로는 신청할 수 없어요', note: '대표, 인원, 위치 가운데 맞지 않는 것이 있어요. 이용할 수 없는 사람이 있으면 일행에서 뺀 뒤 다시 확인해 주세요.', fix: 'PARTY',
  },
  CHANGED: { title: '일행이나 조건을 다시 확인해 주세요', note: '지금 일행과 앞에서 고른 내용이 다르거나 신청할 수 없는 조건이에요.', fix: 'CONDITIONS' },
  ROUTE: { title: '경로가 바뀌었어요', note: '일행 모두 새 경로를 확인한 뒤 다시 신청해 주세요.', fix: 'ROUTE' },
  CONSENT: { title: '아직 동의하지 않은 사람이 있어요', note: '다른 일행과 함께 타려면 일행 모두 동의해야 해요. 누구의 동의가 필요한지 확인해 주세요.', fix: 'CONDITIONS' },
};

type Reads = Pick<PartyApi, 'current' | 'currentCall' | 'roster'>;

function checkParty(current: Current, roster: Roster): PartyCheck {
  const { groupId, participantId, isRepresentative, readyAt, origin, mode } = current;
  const isPool = mode === 'EXTERNAL_POOL';
  const accepted = roster.members.filter((one) => one.status === 'ACCEPTED');
  const representatives = accepted.filter((one) => one.isRepresentative);
  const me = accepted.find((one) => one.isMe);
  const destination = roster.myDropoff;
  const isSure = me?.participantId === participantId && me.isRepresentative === isRepresentative && representatives.length === 1
    && new Set(roster.members.map((one) => one.participantId)).size === roster.members.length
    && roster.confirmedCount === accepted.length && accepted.length <= SEATS[mode] && (!isRepresentative || (!!origin && !!destination))
    && (!isPool || (roster.routeVersion !== null && accepted.every((one) => one.isPoolAgreed !== null)));
  if (!isSure) return { kind: 'UNSURE' };
  if (!isPool && accepted.length === 1) return { kind: 'ALONE' };
  return {
    kind: 'READY',
    party: {
      groupId, participantId, isRepresentative, readyAt, acceptedIds: accepted.map((one) => one.participantId),
      pendingCount: roster.members.filter((one) => one.status === 'PENDING').length,
      route: isRepresentative && origin && destination ? { origin, destination } : null,
      mode, routeVersion: roster.routeVersion, unagreed: isPool ? accepted.filter((one) => !one.isPoolAgreed).map(({ name, isMe }) => ({ name, isMe })) : [],
    },
  };
}

/** 내 일행 → 진행 중인 호출 → 구성원 → 내 일행. 읽는 사이 접수되거나 일행이 바뀌면 섞인 답을 쓰지 않는다. */
export async function readParty(api: Reads): Promise<PartyCheck> {
  const current = await api.current();
  const callId = await api.currentCall();
  if (callId) return { kind: 'CALL', callId };
  if (!current) return { kind: 'NONE' };
  const roster = await api.roster(current);
  const last = await api.current();
  const isStill = last?.groupId === current.groupId && last.participantId === current.participantId && last.isRepresentative === current.isRepresentative;
  if (!last || !isStill) throw failed('일행이 바뀌었어요. 다시 불러와 주세요.');
  return checkParty(last, roster);
}

/** 대표만 견준다. 구성원의 하차지는 대표가 고른 목적지와 다른 것이 정상이다. */
export const isSameRide = ({ isRepresentative, route }: Party, plan: RideRoute) =>
  !isRepresentative || (!!route && isSamePoint(route.origin, plan.origin) && isSamePoint(route.destination, plan.destination));

/** P06, P07. 넘겨받은 조건이 지금 일행의 것인지도 본다. */
export async function readRideParty(api: Reads, plan: RideRoute, conditions: RideConditions): Promise<PartyCheck> {
  const found = await readParty(api);
  if (found.kind !== 'READY') return found;
  const { party } = found;
  const isSame = party.groupId === conditions.groupId && party.mode === conditions.mode && party.acceptedIds.length === conditions.headcount && isSameRide(party, plan);
  return isSame ? found : { kind: 'CHANGED' };
}

// ---- 다른 일행과 함께 타기의 동의

export const canAgree = ({ unagreed }: Party) => unagreed.some((one) => one.isMe);
export const othersToAgree = ({ unagreed }: Party) => unagreed.filter((one) => !one.isMe).map((one) => one.name ?? '일행');

export function createConsent(api: Pick<PartyApi, 'agreePool'>, newKey: () => string) {
  const keys = createPendingKey(newKey);
  return ({ groupId, participantId, routeVersion }: Party) => api.agreePool({ groupId, participantId }, routeVersion!, keys.keyFor([groupId, routeVersion]));
}

export function consentProblem(e: unknown, { acceptedIds }: Party): string | null {
  const code = e instanceof Error && 'code' in e ? e.code : null;
  if (code === 'ROUTE_VERSION_CONFLICT') return '일행이나 경로가 바뀌었어요. 지금 일행을 확인한 뒤 다시 동의해 주세요.';
  if (code !== 'POOL_NOT_ELIGIBLE') return null;
  return acceptedIds.length === 1 ? '본인 확인을 마친 회원만 다른 일행과 함께 탈 수 있어요.'
    : '본인 확인을 마치지 않은 사람이 있거나 일행의 성별이 서로 달라요. 모두 본인 확인을 마친 같은 성별이어야 신청할 수 있어요.';
}

// ---- 확인한 경로

export type Checked = { groupId: string; participantId: string; participantIds: string[]; routePlanId: string; version: number };

/** 대표가 신청으로 넘어갈 수 있는 경로. 지금 수락한 사람이 빠짐없이 내리고 모두 확인했어야 한다. */
export function checkRoute({ groupId, participantId, acceptedIds, isRepresentative }: Party, route: Plan): Checked | null {
  const participantIds = route.stops.flatMap((stop) => stop.participantIds).sort();
  const isEveryone = route.hasAllParticipants && JSON.stringify(participantIds) === JSON.stringify([...acceptedIds].sort());
  const { confirmation } = route;
  const isConfirmed = confirmation?.mine === true && confirmation.confirmed === confirmation.total;
  return isRepresentative && route.groupId === groupId && isEveryone && isConfirmed
    ? { groupId, participantId, participantIds, routePlanId: route.routePlanId, version: route.version } : null;
}

export type Review = { plan: RideRoute; conditions: RideConditions; checked: Checked };

const isRouteGone = (e: unknown) => e instanceof Error && 'code' in e && (e.code === 'ROUTE_PLAN_NOT_FOUND' || e.code === 'ROUTE_VERSION_CONFLICT');

/** P07. 순서를 바꾸면 ID는 그대로고 버전만 올라가므로 둘 다 본다. 접수할 때 서버가 지금 버전을 모두 확인했는지 다시 검사한다. */
export async function readConfirm(api: Reads & Pick<PartyApi, 'latestPlan'>, { plan, conditions, checked }: Review): Promise<PartyCheck> {
  const found = await readRideParty(api, plan, conditions);
  if (found.kind !== 'READY') return found;
  try {
    const now = checkRoute(found.party, await api.latestPlan(checked.groupId, found.party.participantId));
    if (JSON.stringify(now) !== JSON.stringify(checked)) return { kind: 'ROUTE' };
    return found.party.unagreed.length ? { kind: 'CONSENT' } : found;
  } catch (e) {
    if (isRouteGone(e)) return { kind: 'ROUTE' };
    throw e;
  }
}

// ---- 화면보다 오래 남길 것. 앱을 끄거나 로그인이 바뀌면 사라진다

/** 보낸 신청. 결과를 모르면 이 본문과 키로만 다시 보낸다. */
export type Ticket = Review & { key: string; body: ReturnType<typeof callBody> };
/** 마지막으로 보낸 신청의 상태. 화면이 아니라 로그인에 딸려 있어 P07을 나갔다 들어와도 같은 것을 본다. 바뀔 때마다 새 객체라 ===로 견준다. */
export type Sent = { ticket: Ticket } & (
  | { kind: 'SENDING' }
  | { kind: 'UNKNOWN'; message: string } // 답을 받지 못했다. 접수됐을 수도 있다
  | { kind: 'ACCEPTED'; call: CreatedCall } // 아직 어느 화면도 그 호출로 넘어가지 않았다
  | { kind: 'REJECTED'; recovery: Recovery | null; message: string }
  | { kind: 'EXPIRED' } // 접수되지 않은 것을 확인했고, 그때 정한 준비 시각으로는 더 보낼 수 없다
);
export type RideFlow = {
  start: (RideRoute & { mode?: Mode }) | null; // P04 → P05. 새 일행의 처음 위치와 방식
  review: Review | null; // P06 → P07. 일행 모두가 확인한 경로
  sent: Sent | null; // setSent로만 바꾼다
};
const emptyFlow = (): RideFlow => ({ start: null, review: null, sent: null });

/** 결과가 정해지지 않았거나 화면이 결과를 쓰기 전의 신청. 있는 동안에는 새로 신청하지 않는다. */
export const pendingOf = ({ sent }: RideFlow): Ticket | null => (sent && sent.kind !== 'REJECTED' && sent.kind !== 'EXPIRED' ? sent.ticket : null);

const listeners = new Set<() => void>();
export function watchFlows(notify: () => void) {
  listeners.add(notify);
  return () => void listeners.delete(notify);
}

const closed = new WeakSet<Ticket>();
/** 결과가 정해졌거나 버린 신청. 옛 화면이 들고 있어도 다시 보내지 않는다. */
export const isClosed = (ticket: Ticket) => closed.has(ticket);

export function setSent(flow: RideFlow, next: Sent | null) {
  const before = pendingOf(flow);
  flow.sent = next;
  if (before && pendingOf(flow) !== before) closed.add(before);
  listeners.forEach((notify) => notify());
}

/** 그 신청이 확인한 경로만 버린다. 그사이 P06에서 새로 확인한 경로는 남긴다. */
export function dropReview(flow: RideFlow, { checked }: Review) {
  if (flow.review?.checked === checked) flow.review = null;
}

/**
 * 서버가 그 신청을 거절했다. setSent보다 먼저 부른다. 답을 기다리는 동안 P06에서 같은 경로를 다시 확인했으면 객체만 새것이고 거절되기 전의
 * 확인이라 값으로 견준다. 경로 충돌이면 버리고, 다른 거절이면 그 신청의 확인으로 되돌려 P07이 거절을 보여 주게 한다. 다른 버전은 남긴다.
 * 거절된 뒤 P06에서 새로 확인하면 새 객체가 되어 이 거절에 막히지 않는다.
 */
export function rejectReview(flow: RideFlow, { plan, conditions, checked }: Review, isConflict: boolean) {
  const { review } = flow;
  if (!review || JSON.stringify(review.checked) !== JSON.stringify(checked)) return;
  if (isConflict) flow.review = null;
  else if (nameOf(review.plan, review.conditions) === nameOf(plan, conditions)) flow.review = { ...review, checked };
}

/** 호출로 넘어가거나 진행 중인 호출을 찾아 더 물을 것이 없다. 읽는 사이 상태가 바뀌었으면 그대로 둔다. */
export function forget(flow: RideFlow, sent: Sent | null) {
  if (!sent || flow.sent !== sent) return;
  flow.review = null;
  setSent(flow, null);
}

/**
 * P04를 열 때의 조회. 진행 중인 호출이 있거나 접수된 호출이 이미 끝났으면 보낸 신청의 결과를 더 물을 것이 없다.
 * 결과를 모르는 신청이 있으면 새 조건을 고르지 않으므로 기본 동승 조건을 읽지 않는다. 그 조회가 실패해도 결과를 확인하러 갈 수 있다.
 */
export async function readStart(api: Reads, flow: RideFlow, readPreferences: () => Promise<Preferences>): Promise<{ check: PartyCheck; saved: Saved | null }> {
  const before = flow.sent;
  const check = await readParty(api);
  if (check.kind === 'CALL' || before?.kind === 'ACCEPTED') forget(flow, before);
  return { check, saved: check.kind === 'CALL' || pendingOf(flow) ? null : readSaved(await readPreferences()) };
}

/** P04가 조건 대신 보여 줄 신청. 진행 중인 호출이 먼저다. */
export const heldOf = (flow: RideFlow, check: PartyCheck | undefined): Ticket | null => (check && check.kind !== 'CALL' ? pendingOf(flow) : null);

/** 지난 로그인으로 찾으면 어디에도 이어지지 않는 빈 기억을 준다. */
export function createFlows(current: () => number) {
  let session = current();
  let flow = emptyFlow();
  return (asked: number): RideFlow => {
    if (current() !== session) {
      Object.assign(flow, emptyFlow());
      session = current();
      flow = emptyFlow();
    }
    return asked === session ? flow : emptyFlow();
  };
}

const nameOf = (plan: RideRoute, conditions: RideConditions) => JSON.stringify(Object.entries(confirmHref(plan, conditions).params).sort());

/** 주소의 여정과 조건이 P06에서 확인한 것과 같을 때만 준다. */
export const reviewOf = ({ review }: RideFlow, plan: RideRoute | null, conditions: RideConditions | null): Review | null =>
  review && plan && conditions && nameOf(review.plan, review.conditions) === nameOf(plan, conditions) ? review : null;
