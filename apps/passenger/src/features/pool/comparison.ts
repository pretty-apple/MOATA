import type { TargetMode } from './api';
import { routeId, won } from './state.ts';

export const MODE_TEXT: Record<TargetMode | 'EXTERNAL_POOL', string> = { EXTERNAL_POOL: '동승으로 타기', SOLO: '혼자 타기', PARTY_ONLY: '일행끼리만 타기' };

// 견줄 방식 하나. fareKrw는 할인 전 예상 총액이고 seconds는 예상 주행 시간이다
// basisId는 같은 요금 정책과 출발 조건으로 계산했다는 표시다. 서로 다르면 견줄 수 없다
export type Offer<Mode extends string = TargetMode> = Readonly<{
  mode: Mode; fareKrw: number; seconds: number; expiresAt: string; basisId: string; headcount: number; routePlanId: string | null; routeVersion: number | null;
}>;
export type ComparisonSource = { callId: string; version: number; waitLimitAt: string; current: Offer<'EXTERNAL_POOL'>; options: readonly Offer[] };
// endsAt은 견적들의 기한과 최초 대기 마감 가운데 가장 이른 시각이다
export type Comparison = Readonly<ComparisonSource & { endsAt: string }>;
// EMPTY도 그때의 비교다. 기한이 지나면 바꿀 방식이 없다는 답도 버린다
export type ComparisonState = { type: 'IDLE' } | { type: 'LOADING' } | { type: 'ERROR'; message: string } | { type: 'EMPTY' | 'READY'; value: Comparison };

// 화면이 보고 있는 호출. waitLimitAt은 방식을 바꿔도 늘어나지 않는 최초 절대 마감이다
export type ComparisonBasis = { callId: string; version: number; headcount: number; target: TargetMode; waitLimitAt: string };
// 앱 안의 공급 경계다. 바꿀 방식이 없으면 options를 비우고, 계산하지 못했으면 던진다. 모르는 값을 채우거나 상한으로 대신하지 않는다
export type ReadComparison = (basis: ComparisonBasis) => Promise<ComparisonSource>;

export const isAmount = (value: unknown): value is number => Number.isSafeInteger(value) && Number(value) >= 0;

const TIME = /^(\d{4})-(\d\d)-(\d\d)T([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.(\d+))?(?:Z|([+-])([01]\d|2[0-3]):([0-5]\d))$/;

// 시간대가 있고 달력에 있는 시각만 읽는다. 아니면 NaN이라 어떤 비교도 참이 되지 않는다
// Date.parse는 시간대가 없으면 기기의 시간대로 읽고, 없는 날짜를 다음 달로 넘기기도 한다
export function timeOf(value: unknown): number {
  const found = typeof value === 'string' ? TIME.exec(value) : null;
  if (!found) return NaN;
  const [, year, month, day, hour, minute, second, fraction = '', sign, offsetHour, offsetMinute] = found;
  const date = Date.UTC(Number(year), Number(month) - 1, Number(day));
  if (new Date(date).toISOString().slice(0, 10) !== `${year}-${month}-${day}`) return NaN;
  const offset = sign ? (Number(offsetHour) * 60 + Number(offsetMinute)) * (sign === '-' ? -1 : 1) : 0;
  const seconds = (Number(hour) * 60 + Number(minute) - offset) * 60 + Number(second);
  return date + seconds * 1000 + Number(fraction.padEnd(3, '0').slice(0, 3));
}

const isTime = (value: unknown): value is string => !Number.isNaN(timeOf(value));
export const isSameTime = (one: unknown, other: unknown): boolean => timeOf(one) === timeOf(other);
export const earliest = (first: string, ...rest: string[]): string => rest.reduce((before, at) => (timeOf(at) < timeOf(before) ? at : before), first);

// 혼자 타기에는 일행 경로가 없고, 일행끼리만 타기에는 반드시 있다. 확정 경로의 버전은 1부터다
export const isRouteOf = (mode: TargetMode, planId: unknown, version: unknown): boolean =>
  mode === 'SOLO' ? planId === null && version === null : routeId(planId) !== null && isAmount(version) && version > 0;

const isOffer = (offer: Offer<string> | null | undefined, mode: string, headcount: number, basisId: string): boolean =>
  !!offer && offer.mode === mode && offer.headcount === headcount && offer.basisId === basisId && isAmount(offer.fareKrw) &&
  isAmount(offer.seconds) && offer.seconds > 0 && isTime(offer.expiresAt);

// 보던 호출의 비교가 아니거나 하나라도 빠지고 어긋나면 null이다. 일부만 골라 보여 주지 않는다
// 받은 뒤 공급 쪽이 고쳐도 보여 준 내용이 바뀌지 않게 복사해 얼린다
export function comparisonOf(found: ComparisonSource | null | undefined, basis: ComparisonBasis): Comparison | null {
  if (!routeId(basis.callId) || !isAmount(basis.version)) return null;
  if (!found || found.callId !== basis.callId || found.version !== basis.version || !Array.isArray(found.options)) return null;
  if (!isSameTime(found.waitLimitAt, basis.waitLimitAt)) return null;
  const { current, options } = found;
  if (!current || typeof current.basisId !== 'string' || !current.basisId.trim()) return null;
  if (!isOffer(current, 'EXTERNAL_POOL', basis.headcount, current.basisId)) return null;
  const hasNoRoute = current.routePlanId === null && current.routeVersion === null;
  if (!hasNoRoute && !isRouteOf('PARTY_ONLY', current.routePlanId, current.routeVersion)) return null;
  if (options.length > 1) return null; // 인원마다 바꿀 수 있는 방식은 하나다
  for (const one of options) {
    if (!isOffer(one, basis.target, basis.headcount, current.basisId) || !isRouteOf(basis.target, one.routePlanId, one.routeVersion)) return null;
    // 일행끼리만 타기는 지금 호출의 확정 경로를 그대로 쓴다
    if (basis.target === 'PARTY_ONLY' && (one.routePlanId !== current.routePlanId || one.routeVersion !== current.routeVersion)) return null;
  }
  const endsAt = earliest(basis.waitLimitAt, current.expiresAt, ...options.map((one) => one.expiresAt));
  return Object.freeze({
    callId: found.callId, version: found.version, waitLimitAt: found.waitLimitAt, endsAt,
    current: Object.freeze({ ...current }), options: Object.freeze(options.map((one) => Object.freeze({ ...one }))),
  });
}

// 경로를 눈으로 가리는 짧은 부호. ID의 앞이나 뒤만 자르면 다른 경로가 같아 보일 수 있어 전체로 만든다(FNV-1a)
export function routeCode(planId: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < planId.length; i++) hash = Math.imul(hash ^ planId.charCodeAt(i), 0x01000193);
  return (hash >>> 0).toString(36).toUpperCase().padStart(7, '0');
}
export const routeText = (planId: string | null, version: number | null = null) =>
  planId === null || version === null ? '일행 경로 없음' : `일행 경로 ${routeCode(planId)} · 버전 ${version}`;

// 분으로 묶으면 다른 방식이 같아 보이므로 초까지 보인다
export const durationText = (seconds: number) => `${Math.floor(seconds / 60)}분 ${seconds % 60}초`;
export const deadlineText = (at: string) =>
  new Date(timeOf(at)).toLocaleTimeString('ko-KR', { hour: 'numeric', minute: '2-digit', second: '2-digit' });

const offerRows = (name: string, offer: Offer<keyof typeof MODE_TEXT>, version: number): [string, string][] => [
  [name, MODE_TEXT[offer.mode]], ['예상 총 요금', won(offer.fareKrw)], ['예상 주행 시간', durationText(offer.seconds)], ['인원', `${offer.headcount}명`],
  ['경로', routeText(offer.routePlanId, offer.routeVersion)], ['호출 버전', String(version)], ['이 금액의 기한', deadlineText(offer.expiresAt)],
];

// 비교 화면에 보일 줄. left는 endsAt까지 남은 초다
export const comparisonRows = ({ current, options, version, waitLimitAt }: Comparison, left: number) => ({
  current: offerRows('지금 방식', current, version),
  options: options.map((one) => ({ mode: one.mode, items: offerRows('바꿀 방식', one, version) })),
  limits: [['상대를 기다리는 마감', deadlineText(waitLimitAt)], ['이 비교의 유효 시간', `${left}초`]] as [string, string][],
});
