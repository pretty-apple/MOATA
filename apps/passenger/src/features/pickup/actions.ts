import { ApiError } from '@moata/shared/src/api.ts';
import type { CallDetail } from '../call-recovery/recovery.ts';

export type Arrival = {
  call_id: string; proposal_id: string; arrived_count: number; total_count: number;
  members: { participant_id: string; arrived_at: string | null }[];
};
export type Estimate = {
  can_cancel: boolean; fee_krw: number; fee_reason: string; today_cancel_count: number;
  will_be_restricted: boolean; restricted_until: string | null;
};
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

export function cancellation(call: Snapshot, tripId: string | null, estimate: Estimate, reason: keyof typeof reasons) {
  if (!estimate.can_cancel || !count(estimate.fee_krw) || !count(call.state_version) || call.trip_id !== tripId ||
      !(tripId ? call.status === 'CONFIRMED' : ['REQUESTED', 'PROVISIONAL'].includes(call.status))) stale();
  return { reason, confirmed_fee_krw: estimate.fee_krw, state_version: call.state_version, trip_id: tripId };
}

export function available(until: string | null, now: number | null) {
  return until === null || (now !== null && now < Date.parse(until));
}

export function recoveryBody(data: Recovery, decision: Decision, now: number | null) {
  if (!count(data.state_version) || !data.options.includes(decision) || !available(data.decide_by, now)) stale();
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
