/**
 * 호출 신청 화면끼리 넘기는 주소와 값. 앞뒤 화면을 만드는 사람은 이 파일만 보면 된다.
 *
 *   P02 출발지와 목적지 → P04 동승 조건 → (P05 · P06) → P07 신청 전 지연 안내 → P18 지연 알림과 취소
 *   일반 호출과 시간 예약은 P02의 시트에서 바로 신청한다. 승차장은 서버가 정한다.
 *
 * 보내는 쪽: router.push(conditionsHref(route))
 * 받는 쪽:   const route = readRideRoute(useLocalSearchParams())   // 값이 빠졌거나 틀리면 null
 *
 * 주소에 실리는 값은 모두 글자라서 숫자는 read 함수가 되돌린다. 0도 값이므로 `if (stateVersion)`처럼 검사하지 않는다.
 */
export const PATHS = {
  route: '/ride-request', // P02
  conditions: '/ride-request/conditions', // P04
  partyRoute: '/ride-request/party-route', // P06. 임시 주소. P06을 만드는 사람이 정하면 여기만 바꾼다
  confirm: '/ride-request/confirm', // P07
  matching: '/calls/[callId]/matching', // P18
} as const;

export type Place = { name: string; address: string; lat: number; lng: number };
export type RideRoute = { origin: Place; destination: Place };
export type RideKind = 'SOLO' | 'PARTY' | 'RESERVATION';

/** P04(~P06) → P07. RideRoute와 함께 넘긴다. 이름과 값이 POST /calls의 칸과 같다. */
export type RideConditions = {
  mode: 'SOLO' | 'PARTY_ONLY' | 'EXTERNAL_POOL';
  taxiType: 'MEDIUM' | 'LARGE';
  headcount: number; // 나를 포함한 우리 일행
  waitLimitMinutes: number;
  walkLimitMinutes?: number;
  detourLimitMinutes?: number;
  maxSize?: number; // 다른 팀을 포함한 최대 인원
  genderRule?: 'SAME_GENDER' | 'ANY'; // EXTERNAL_POOL이면 필수
  groupId?: string; // 초대한 일행이 있으면 필수
  routePlanId?: string; // 초대한 일행이 있으면 필수
};

export const SOLO_HEADCOUNTS = [1, 2, 3, 4] as const; // 일반 택시에 타는 사람. 나를 포함한다
/** 기획에 혼자 타기의 대기 한도가 없어 기본 동승 조건과 같은 10분을 쓴다. */
const SOLO_WAIT_MINUTES = 10;

/** 일반 호출. 일반 택시만 부른다. */
export const soloConditions = (headcount: number): RideConditions => ({ mode: 'SOLO', taxiType: 'MEDIUM', headcount, waitLimitMinutes: SOLO_WAIT_MINUTES });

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
const filled = (values: Record<string, string | number | undefined>) =>
  Object.fromEntries(Object.entries(values).flatMap(([name, value]) => (value === undefined ? [] : [[name, String(value)]])));

export const rideHref = (kind: RideKind, route?: RideRoute | null, headcount?: number): Href => ({
  pathname: PATHS.route, params: { ...(route ? routeParams(route) : null), ...filled({ kind, headcount }) },
});
export const destinationHref = (destination: Place): Href => ({ pathname: PATHS.route, params: placeParams('destination', destination) });
/** 끝난 예약 → 시트의 예약. 경유지, 차종, 인원과 그 호출의 번호도 넘긴다. */
export const rebookHref = ({ via, taxi_type, headcount, call_id, ...route }: RideRoute & { via: Place | null; taxi_type: string; headcount: number; call_id: string }): Href => {
  const { pathname, params } = rideHref('RESERVATION', route, headcount);
  return { pathname, params: { ...params, ...(via ? placeParams('via', via) : null), ...filled({ taxiType: taxi_type, parentCallId: call_id }) } };
};
export const conditionsHref = (route: RideRoute): Href => ({ pathname: PATHS.conditions, params: routeParams(route) });
export const confirmHref = (route: RideRoute, conditions: RideConditions): Href => ({ pathname: PATHS.confirm, params: { ...routeParams(route), ...filled(conditions) } });
/** P07 → P06. 신청하는 사이 일행 경로가 바뀌었다. 옛 routePlanId는 넘기지 않는다. P06이 groupId로 최신 경로를 불러온다. */
export const partyRouteHref = (route: RideRoute, { routePlanId: _, ...conditions }: RideConditions): Href => ({
  pathname: PATHS.partyRoute, params: { ...routeParams(route), ...filled(conditions) },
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

/** 시트의 처음 값. 다시 예약하는 것이 아니면 경유지 없이 일반 택시, 1명이다. */
export const readRideStart = (params: Params) => ({
  route: readRideRoute(params),
  destination: readPlace(params, 'destination'),
  kind: oneOf(params, 'kind', ['SOLO', 'PARTY', 'RESERVATION']) ?? 'SOLO',
  via: readPlace(params, 'via'),
  taxiType: oneOf(params, 'taxiType', ['MEDIUM', 'DELUXE']) ?? 'MEDIUM',
  headcount: SOLO_HEADCOUNTS.find((one) => one === countOf(params, 'headcount')) ?? 1,
  parentCallId: textOf(params, 'parentCallId'),
});

export function readRideConditions(params: Params): RideConditions | null {
  const mode = oneOf(params, 'mode', ['PARTY_ONLY', 'EXTERNAL_POOL']);
  const taxiType = oneOf(params, 'taxiType', ['MEDIUM', 'LARGE']);
  const headcount = countOf(params, 'headcount');
  const waitLimitMinutes = countOf(params, 'waitLimitMinutes');
  const genderRule = oneOf(params, 'genderRule', ['SAME_GENDER', 'ANY']);
  if (!mode || !taxiType || !headcount || waitLimitMinutes === undefined) return null;
  if (mode === 'EXTERNAL_POOL' && !genderRule) return null;
  return {
    mode, taxiType, headcount, waitLimitMinutes, genderRule,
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
