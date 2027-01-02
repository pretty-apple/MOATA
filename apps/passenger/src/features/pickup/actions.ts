import { ApiError } from '@moata/shared/src/api.ts';
import { koreaTime } from '@moata/shared/src/format.ts';
import type { CallDetail } from '../call-recovery/recovery.ts';

export type Arrival = {
  call_id: string; proposal_id: string; arrived_count: number; total_count: number;
  members: { participant_id: string; arrived_at: string | null }[];
};
/** 오늘 취소한 횟수와, 지금 취소하면 새 호출과 예약이 막히는지. 셀 수 없으면 null이다. */
export type CancelLimit = { today_cancel_count: number | null; will_be_restricted: boolean | null; restricted_until: string | null };
export type Estimate = CancelLimit & { can_cancel: boolean; fee_krw: number; fee_reason: string };
export type Snapshot = Pick<CallDetail, 'call_id' | 'trip_id' | 'state_version' | 'status'>;
export const reasons = {
  CHANGE_OF_PLAN: '일정 변경', LONG_WAIT: '긴 대기 시간', OTHER_TRANSPORT: '다른 교통수단 이용', ETC: '기타',
};
export const decisions = {
  REMATCH: '택시 다시 찾기', DEPART_WITH_REMAINING: '남은 인원으로 출발 동의',
  FREE_CANCEL: '무료 취소', TAKE_OVER_REPRESENTATIVE: '대표 이어받기',
};
export type Decision = keyof typeof decisions;
export type Recovery = {
  call_id: string; situation: string; remaining_passenger_count: number; party_fare_estimate_krw: number | null;
  party_fare_cap_krw: number | null; options: Decision[]; decide_by: string | null; state_version: number;
};
export type Alternative = {
  proposal_id: string; version: number; pickup: { name: string; bay_name: string }; pickup_at: string;
  walk_seconds: number; wait_seconds: number; party_fare_estimate_krw: number; party_fare_cap_krw: number | null;
  is_consent_required: boolean; is_representative: boolean; consent_reasons: string[]; decision: 'ACCEPTED' | 'DECLINED' | null;
  before: Offer; arrival_at: string; is_all_answered: boolean; respond_by: string | null; expires_at: string;
};
export type Offer = { pickup_at: string; walk_seconds: number | null; estimate_krw: number };
export type Changes = {
  call_id: string; is_changed: boolean; current: { name: string; is_closed: boolean } | null; current_offer: Offer | null;
  alternatives: Alternative[]; other_zones: (Offer & { pickup_zone_id: string; name: string })[];
};

const count = (n: unknown): n is number => Number.isSafeInteger(n) && Number(n) >= 0;
export function stale(): never {
  throw new ApiError(409, 'STALE_CALL', '호출 상태가 바뀌었어요. 최신 내용을 다시 확인해 주세요.');
}

/** 취소하기 전에 보여 줄 두 줄. 호출과 예약이 함께 쓴다. 이미 막혀 있을 때도 맞는 말이어야 한다. 제한은 늘 그날 풀리므로 시각만 적는다. */
export function limitRows({ today_cancel_count, will_be_restricted, restricted_until }: CancelLimit): [string, string, 'receipt' | 'lock'][] {
  const limit = will_be_restricted == null ? '확인 중' : !will_be_restricted ? '없음' : restricted_until ? `${koreaTime(restricted_until)}까지` : '제한 예정';
  return [['오늘 취소', today_cancel_count == null ? '확인 중' : `${today_cancel_count}회`, 'receipt'], ['취소 뒤 이용 제한', limit, 'lock']];
}

/** 취소 응답의 시각이 아직 지나지 않았는지. 답을 놓치고 늦게 다시 보내면 이미 풀린 시각이 온다. now는 옛 응답에 밀리지 않는 clock.past()다. */
export const isRestricted = (until: string | null | undefined, now: number | null) => !!until && available(until, now ?? 0);

/** 승객이 지금 보는 화면이 이 번호의 names 가운데 하나인지. 취소한 배정이 사라지며 버튼이 먼저 내려가도 떠난 것으로 보지 않는다. */
export const isShowing = (route: { name: string; params?: object } | undefined, names: string[], id: string) =>
  !!route && names.includes(route.name) && Object.values(route.params ?? {}).includes(id);

export function cancellation(call: Snapshot, tripId: string | null, estimate: Estimate, reason: keyof typeof reasons) {
  if (!estimate.can_cancel || !count(estimate.fee_krw) || !count(call.state_version) || call.trip_id !== tripId ||
      !(tripId ? call.status === 'CONFIRMED' : ['REQUESTED', 'PROVISIONAL'].includes(call.status))) stale();
  return { reason, confirmed_fee_krw: estimate.fee_krw, state_version: call.state_version, trip_id: tripId };
}

export function available(until: string | null, now: number | null) {
  return until === null || (now !== null && now < Date.parse(until));
}

/** 이 선택의 기한. 재탐색과 함께 온 기한은 재탐색의 것이라 출발과 무료 취소를 막지 않는다. */
export const deadlineOf = ({ options, decide_by }: Pick<Recovery, 'options' | 'decide_by'>, decision: Decision) =>
  decision !== 'REMATCH' && options.includes('REMATCH') ? null : decide_by;

/** 시간대가 있는 ISO 일시이고 실제 있는 날짜인지. Date.parse는 '2027'이나 2월 30일도 읽는다. */
export function isTime(at: unknown): at is string {
  const found = typeof at === 'string' && /^(\d{4}-\d\d-\d\d)T([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$/.exec(at);
  const day = found && new Date(found[1] + 'T00:00:00Z');
  return !!day && !Number.isNaN(day.getTime()) && day.toISOString().slice(0, 10) === found[1];
}

export function recoveryBody(data: Recovery, decision: Decision, now: number | null) {
  if (!count(data.state_version) || !data.options.includes(decision) || !available(deadlineOf(data, decision), now)) stale();
  // 재탐색은 기한과 상한이 있어야만 열린다. 없으면 기한이 없는 것이 아니라 근거가 빠진 답이다
  if (decision === 'REMATCH' && (!isTime(data.decide_by) || !count(data.party_fare_cap_krw))) stale();
  const base = { decision, state_version: data.state_version };
  if (decision === 'REMATCH' || decision === 'FREE_CANCEL') return base;
  if (!count(data.party_fare_cap_krw) || !count(data.remaining_passenger_count) || data.remaining_passenger_count < 1) stale();
  return { ...base, confirmed_cap_krw: data.party_fare_cap_krw, confirmed_headcount: data.remaining_passenger_count };
}

export function arrivalBody(minutes: number | null, now: number | null) {
  if (minutes === null) return { type: 'ASK' };
  if (now === null || !count(minutes)) stale();
  return { type: 'REPLY', expected_arrival_at: new Date(now + minutes * 60000).toISOString() };
}

export function verifyArrival(data: Arrival, call: string, proposal: string | null) {
  if (!data.proposal_id || data.call_id !== call || (proposal && proposal !== data.proposal_id)) stale();
  return data;
}
