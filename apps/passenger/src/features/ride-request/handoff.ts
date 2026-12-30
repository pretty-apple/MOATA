/**
 * 호출 신청 화면끼리 넘기는 주소와 값. 앞뒤 화면을 만드는 사람은 이 파일만 보면 된다.
 *
 *   P02 출발지와 목적지 → P03 실시간 승차장 비교 → P04 동승 조건 → (P05 · P06) → P07 신청 전 지연 안내 → P18 지연 알림과 취소
 *   혼자 타기(SOLO)는 함께 탈 조건이 없어 P03에서 P07로 바로 간다.
 *
 * 보내는 쪽: router.push(conditionsHref(plan))
 * 받는 쪽:   const plan = readRidePlan(useLocalSearchParams())   // 값이 빠졌거나 틀리면 null
 *
 * 주소에 실리는 값은 모두 글자라서 숫자는 read 함수가 되돌린다. 0도 값이므로 `if (stateVersion)`처럼 검사하지 않는다.
 */
export const PATHS = {
  route: '/ride-request', // P02
  pickupZone: '/ride-request/pickup-zone', // P03
  conditions: '/ride-request/conditions', // P04
  partyRoute: '/ride-request/party-route', // P06. 임시 주소. P06을 만드는 사람이 정하면 여기만 바꾼다
  confirm: '/ride-request/confirm', // P07
  matching: '/calls/[callId]/matching', // P18
  reservation: '/me/reservations/new', // 시간 예약. P02에서 갈라진다
} as const;

export type Place = { name: string; address: string; lat: number; lng: number };
export type RideRoute = { origin: Place; destination: Place };
export type PickupZone = { pickupZoneId: string; pickupZoneName: string };

/** P03 → P04. 승차장을 불러오지 못했거나 고르지 않았으면 pickupZone이 null이다. */
export type RidePlan = RideRoute & { pickupZone: PickupZone | null };

/** P04(~P06) → P07. 혼자 타기는 P03 → P07. RidePlan과 함께 넘긴다. readyInMinutes 말고는 이름과 값이 POST /calls의 칸과 같다. */
export type RideConditions = {
  mode: 'SOLO' | 'PARTY_ONLY' | 'EXTERNAL_POOL';
  taxiType: 'MEDIUM' | 'LARGE';
  headcount: number; // 나를 포함한 우리 일행
  readyInMinutes: 0 | 5 | 10; // 지금, 5분 뒤, 10분 뒤. 실제 시각은 P07에서 신청을 누를 때 정한다. 서버가 10초 안에 받아야 한다
  waitLimitMinutes: number;
  walkLimitMinutes?: number;
  detourLimitMinutes?: number;
  maxSize?: number; // 다른 팀을 포함한 최대 인원
  genderRule?: 'SAME_GENDER' | 'ANY'; // EXTERNAL_POOL이면 필수
  groupId?: string; // 초대한 일행이 있으면 필수
  routePlanId?: string; // 초대한 일행이 있으면 필수
};

export const SOLO_HEADCOUNTS = [1, 2, 3, 4] as const; // 일반 택시에 타는 사람. 나를 포함한다
/** 기획에 혼자 타기의 대기 한도가 없어 기본 동승 조건과 같은 10분을 쓴다. 서버는 신청한 때부터 세므로 출발할 때까지의 시간을 더한다. */
const SOLO_WAIT_MINUTES = 10;

/** 혼자 타기. 일반 택시만 부르고, 인원과 출발 시각은 P07에서 고른다. */
export const soloConditions = (headcount: number, readyInMinutes: RideConditions['readyInMinutes']): RideConditions => ({
  mode: 'SOLO', taxiType: 'MEDIUM', headcount, readyInMinutes, waitLimitMinutes: readyInMinutes + SOLO_WAIT_MINUTES,
});

/** P07 → P18. 서버의 state_version은 0부터 센다. null은 "받지 못함"이고 0과 다르다. */
export type CreatedCall = { callId: string; stateVersion: number | null };

type Params = Record<string, string | string[] | undefined>;
type Href = { pathname: string; params: Record<string, string> };

type Which = 'origin' | 'destination' | 'via';
const placeParams = (which: Which, { name, address, lat, lng }: Place) => ({
  [`${which}Name`]: name,
  [`${which}Address`]: address,
  [`${which}Lat`]: String(lat),
  [`${which}Lng`]: String(lng),
});
const routeParams = ({ origin, destination }: RideRoute) => ({ ...placeParams('origin', origin), ...placeParams('destination', destination) });
const planParams = ({ pickupZone, ...route }: RidePlan) => ({ ...routeParams(route), ...pickupZone });
const filled = (values: Record<string, string | number | undefined>) =>
  Object.fromEntries(Object.entries(values).flatMap(([name, value]) => (value === undefined ? [] : [[name, String(value)]])));

/** P02 → P03. 혼자 타면 승차장을 고른 뒤 P04를 건너뛴다. */
export const pickupZoneHref = (route: RideRoute, isSolo = false): Href => ({
  pathname: PATHS.pickupZone, params: { ...routeParams(route), ...(isSolo ? { mode: 'SOLO' } : null) },
});
export const readIsSolo = (params: Params): boolean => textOf(params, 'mode') === 'SOLO';
/** P02 → 시간 예약 */
export const reservationHref = (route: RideRoute): Href => ({ pathname: PATHS.reservation, params: routeParams(route) });
/** 끝난 예약 → 시간 예약. 경유지, 차종, 인원과 그 호출의 번호도 넘긴다. */
export const rebookHref = ({ via, taxi_type, headcount, call_id, ...route }: RideRoute & { via: Place | null; taxi_type: string; headcount: number; call_id: string }): Href => ({
  pathname: PATHS.reservation,
  params: { ...routeParams(route), ...(via ? placeParams('via', via) : null), ...filled({ taxiType: taxi_type, headcount, parentCallId: call_id }) },
});
export const conditionsHref = (plan: RidePlan): Href => ({ pathname: PATHS.conditions, params: planParams(plan) });
export const confirmHref = (plan: RidePlan, conditions: RideConditions): Href => ({ pathname: PATHS.confirm, params: { ...planParams(plan), ...filled(conditions) } });
/** P03 → P07. 혼자 타기 */
export const soloHref = (plan: RidePlan): Href => confirmHref(plan, soloConditions(1, 0));
/** P07 → P06. 신청하는 사이 일행 경로가 바뀌었다. 옛 routePlanId는 넘기지 않는다. P06이 groupId로 최신 경로를 불러온다. */
export const partyRouteHref = (plan: RidePlan, { routePlanId: _, ...conditions }: RideConditions): Href => ({
  pathname: PATHS.partyRoute, params: { ...planParams(plan), ...filled(conditions) },
});
export const matchingHref = ({ callId, stateVersion }: CreatedCall): Href => ({ pathname: PATHS.matching, params: filled({ callId, stateVersion: stateVersion ?? undefined }) });

function textOf(params: Params, name: string): string | undefined {
  const value = params[name];
  return (Array.isArray(value) ? value[0] : value)?.trim() || undefined;
}

function numberOf(params: Params, name: string): number | undefined {
  const text = textOf(params, name);
  return text !== undefined && Number.isFinite(Number(text)) ? Number(text) : undefined;
}

function countOf(params: Params, name: string): number | undefined {
  const number = numberOf(params, name);
  return number !== undefined && Number.isInteger(number) && number >= 0 ? number : undefined;
}

function oneOf<T extends string>(params: Params, name: string, allowed: readonly T[]): T | undefined {
  const text = textOf(params, name);
  return allowed.find((one) => one === text);
}

function readPlace(params: Params, which: Which): Place | null {
  const name = textOf(params, `${which}Name`);
  const lat = numberOf(params, `${which}Lat`);
  const lng = numberOf(params, `${which}Lng`);
  if (name === undefined || lat === undefined || lng === undefined) return null;
  return { name, address: textOf(params, `${which}Address`) ?? '', lat, lng };
}

export function readRideRoute(params: Params): RideRoute | null {
  const origin = readPlace(params, 'origin');
  const destination = readPlace(params, 'destination');
  return origin && destination ? { origin, destination } : null;
}

/** 시간 예약 화면의 처음 값. 다시 예약하는 것이 아니면 경유지 없이 일반 택시, 1명이다. */
export const readReservation = (params: Params) => ({
  via: readPlace(params, 'via'),
  taxiType: oneOf(params, 'taxiType', ['MEDIUM', 'DELUXE']) ?? 'MEDIUM',
  headcount: [1, 2, 3, 4].find((one) => one === countOf(params, 'headcount')) ?? 1,
  parentCallId: textOf(params, 'parentCallId'),
});

export function readRidePlan(params: Params): RidePlan | null {
  const route = readRideRoute(params);
  const pickupZoneId = textOf(params, 'pickupZoneId');
  return route && { ...route, pickupZone: pickupZoneId === undefined ? null : { pickupZoneId, pickupZoneName: textOf(params, 'pickupZoneName') ?? '' } };
}

export function readRideConditions(params: Params): RideConditions | null {
  const mode = oneOf(params, 'mode', ['SOLO', 'PARTY_ONLY', 'EXTERNAL_POOL']);
  const taxiType = oneOf(params, 'taxiType', ['MEDIUM', 'LARGE']);
  const headcount = countOf(params, 'headcount');
  const readyInMinutes = ([0, 5, 10] as const).find((one) => one === countOf(params, 'readyInMinutes'));
  const waitLimitMinutes = countOf(params, 'waitLimitMinutes');
  const genderRule = oneOf(params, 'genderRule', ['SAME_GENDER', 'ANY']);
  // 나머지 조건은 정해져 있다. 주소에 일행이나 동승 조건이 남아 있어도 보내지 않는다
  if (mode === 'SOLO') {
    const riders = SOLO_HEADCOUNTS.find((one) => one === headcount);
    return riders && readyInMinutes !== undefined ? soloConditions(riders, readyInMinutes) : null;
  }
  if (!mode || !taxiType || !headcount || readyInMinutes === undefined || waitLimitMinutes === undefined) return null;
  if (mode === 'EXTERNAL_POOL' && !genderRule) return null;
  return {
    mode, taxiType, headcount, readyInMinutes, waitLimitMinutes, genderRule,
    walkLimitMinutes: countOf(params, 'walkLimitMinutes'),
    detourLimitMinutes: countOf(params, 'detourLimitMinutes'),
    maxSize: countOf(params, 'maxSize'),
    groupId: textOf(params, 'groupId'),
    routePlanId: textOf(params, 'routePlanId'),
  };
}

export function readCreatedCall(params: Params): CreatedCall | null {
  const callId = textOf(params, 'callId');
  return callId === undefined ? null : { callId, stateVersion: countOf(params, 'stateVersion') ?? null };
}
