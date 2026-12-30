export type Decision = 'ACCEPTED' | 'DECLINED';
export type Limits = { walk_limit_minutes: number | null; wait_limit_minutes: number | null; detour_limit_minutes: number | null; max_size: number | null };
export type LimitName = keyof Limits;
export type LimitChanges = Partial<Record<LimitName, number>>;
export type Preferences = Limits & { taxi_type: string | null; gender_rule: string | null };
export type ProposalSummary = { proposal_id: string; status: string; expires_at: string; decision: Decision | null; close_reason: string | null };

export type Matching = {
  call_id: string;
  call_status: string;
  matching_status: string;
  elapsed_seconds: number;
  wait_limit_at: string | null;
  remaining_seconds: number | null;
  is_representative: boolean;
  preferences: Preferences;
  proposal: ProposalSummary | null;
  state_version: number;
};

export type Stop = { sequence: number; arrival_seconds: number; is_mine: boolean };

export type Proposal = {
  proposal_id: string;
  call_id: string;
  version: number;
  status: string;
  expires_at: string;
  pickup_at: string;
  entrance: string | null;
  is_representative: boolean;
  is_response_required: boolean;
  decision: Decision | null;
  companion_count: number;
  solo_fare_est: number;
  pooled_fare_est: number;
  fare_cap: number | null;
  detour_seconds: number | null;
  wait_seconds: number | null;
  stops: Stop[];
  close_reason: string | null;
  state_version: number;
};

export type FareSegment = { sequence: number; fare_estimate_krw: number; rider_count: number; my_amount_krw: number };

export type FareEstimates = {
  proposal_id: string;
  version: number; // 제안의 version이다. state_version이 아니다
  call_id: string;
  quote_id: string;
  solo_fare_estimate_krw: number;
  party_fare_estimate_krw: number;
  party_fare_cap_krw: number;
  saving_krw: number;
  my_fare_estimate_krw: number;
  segments: FareSegment[];
};

export type Trip = {
  trip_id: string;
  status: string;
  pickup_at: string;
  entrance: string | null;
  driver: { name: string };
  vehicle: { plate_number: string; model: string | null; color: string | null; taxi_type: string };
};

export type Dispatch = {
  call_id: string;
  call_status: string;
  dispatch_status: string;
  proposal: ProposalSummary | null;
  trip: Trip | null;
  state_version: number;
};

// 조건 변경의 응답에서 쓰는 것만 적는다. 바뀐 것이 없으면 번호가 그대로고, 같은 키로 다시 보내면 처음 번호가 온다
export type MatchingReceipt = { call_id: string; state_version: number };

export type TargetMode = 'SOLO' | 'PARTY_ONLY';
export type ConversionEstimate = {
  target_mode: TargetMode;
  route_plan_id: string | null; // 혼자 타기에는 일행 경로가 없다
  route_version: number | null;
  total_fare_estimate_krw: number;
  my_fare_estimate_krw: number;
  calculated_at: string;
  quote_id: string;
  expires_at: string;
};
export type ConversionBody = { target_mode: TargetMode; route_plan_id?: string; confirmed_fare_estimate_krw: number; quote_id: string };
// 새 호출의 내용은 다시 조회한다. 여기서는 어느 호출로 이어졌는지만 쓴다
export type ConversionReceipt = { previous_call_id: string; call_id: string; mode: string; status: string };
// 바꾸기 전 호출 상세에서 쓰는 것
export type ConvertedCall = {
  call_id: string; mode: string; status: string; trip_id: string | null; wait_limit_at: string | null; state_version: number; headcount: number;
};

// canResend는 401로 토큰을 갱신한 뒤 같은 요청을 다시 보내기 직전에 묻는다. false면 보내지 않고 NOT_RESENT로 거절한다
type Options = { body?: unknown; idempotencyKey?: string; canResend?: () => boolean };
type Client = { request<T>(method: 'GET' | 'PATCH' | 'POST', path: string, options?: Options): Promise<T> };

const PREFERENCES = '/customer/me/pool-preferences';
const callPath = (callId: string, rest: string) => `/customer/calls/${encodeURIComponent(callId)}/${rest}`;
const proposalPath = (proposalId: string) => `/customer/dispatch-proposals/${encodeURIComponent(proposalId)}`;

// 쓰기의 응답은 처리한 때의 기록이라 화면 상태로 쓰지 않는다. 호출 조건 변경만 번호를 기억하려고 형식을 정한다
export const createPoolApi = (client: Client) => ({
  readPreferences: () => client.request<Preferences>('GET', PREFERENCES),
  savePreferences: (changes: LimitChanges, idempotencyKey: string) => client.request<unknown>('PATCH', PREFERENCES, { body: changes, idempotencyKey }),
  readMatching: (callId: string) => client.request<Matching>('GET', callPath(callId, 'matching')),
  changeMatching: (callId: string, version: number, changes: LimitChanges, idempotencyKey: string) =>
    client.request<MatchingReceipt>('PATCH', callPath(callId, 'preferences'), { body: { version, ...changes }, idempotencyKey }),
  readProposal: (proposalId: string) => client.request<Proposal>('GET', proposalPath(proposalId)),
  readFareEstimates: (proposalId: string) => client.request<FareEstimates>('GET', `${proposalPath(proposalId)}/fare-estimates`),
  readDispatch: (callId: string) => client.request<Dispatch>('GET', callPath(callId, 'dispatch')),
  readCall: (callId: string) => client.request<ConvertedCall>('GET', `/customer/calls/${encodeURIComponent(callId)}`),
  estimateConversion: (callId: string, mode: TargetMode) =>
    client.request<ConversionEstimate>('GET', callPath(callId, `conversion-estimates?target_mode=${mode}`)),
  convert: (callId: string, body: ConversionBody, idempotencyKey: string, canResend?: () => boolean) =>
    client.request<ConversionReceipt>('POST', callPath(callId, 'conversions'), { body, idempotencyKey, ...(canResend ? { canResend } : {}) }),
  respond: (proposalId: string, version: number, decision: Decision, idempotencyKey: string) =>
    client.request<unknown>('POST', `${proposalPath(proposalId)}/responses`, { body: { version, decision }, idempotencyKey }),
});
