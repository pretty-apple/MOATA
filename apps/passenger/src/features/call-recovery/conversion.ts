import type { CallDetail } from './recovery.ts';

/** 화면이 보여 준 견적을 가리키는 앱 내부 값. 서버 응답 필드와의 대응은 계약이 정해진 뒤 잇는다. */
export type Quote = { id: string; callId: string; version: number; headcount: number; expiresAt: string };
export type Latest = Pick<CallDetail, 'call_id' | 'state_version' | 'headcount' | 'trip_id'>;
export type Consent =
  | { phase: 'IDLE'; quote: null }
  | { phase: 'SHOWN' | 'AGREED' | 'SENDING' | 'RECHECK' | 'DONE'; quote: Quote };

export const idle: Consent = { phase: 'IDLE', quote: null };

const isId = (id: unknown) => typeof id === 'string' && !!id.trim();

/** 시간대가 있는 ISO 일시이고 실제 있는 날짜인지. */
function isTime(at: unknown) {
  const found = typeof at === 'string' && /^(\d{4}-\d\d-\d\d)T([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$/.exec(at);
  const day = found && new Date(found[1] + 'T00:00:00Z');
  return !!day && !Number.isNaN(day.getTime()) && day.toISOString().slice(0, 10) === found[1];
}

/** 견적이 지금 호출의 것이고 유효한지. 배정이 먼저 확정됐으면 전환할 수 없다. */
function isCurrent({ id, callId, version, headcount, expiresAt }: Quote, call: Latest | null, now: number | null) {
  return isId(id) && isId(callId) && Number.isSafeInteger(version) && version >= 0 && Number.isSafeInteger(headcount) && headcount > 0 &&
    !!call && call.call_id === callId && call.state_version === version && call.headcount === headcount && call.trip_id === null &&
    now !== null && isTime(expiresAt) && now < Date.parse(expiresAt);
}

/** 보냈거나 결과를 모르는 동안에는 바꾸지 않는다. */
const isLocked = ({ phase }: Consent) => phase === 'SENDING' || phase === 'RECHECK' || phase === 'DONE';

/** 새 견적을 보여 주면 이전 동의는 사라진다. 원본이 바뀌어도 동의한 값이 달라지지 않게 복사한다. */
export const show = (state: Consent, quote: Quote): Consent => (isLocked(state) ? state : { phase: 'SHOWN', quote: Object.freeze({ ...quote }) });

/** 조회할 때마다 부른다. 어긋난 견적과 동의를 지운다. */
export const refresh = (state: Consent, call: Latest | null, now: number | null): Consent =>
  isLocked(state) || !state.quote || isCurrent(state.quote, call, now) ? state : idle;

export function agree(state: Consent, call: Latest | null, now: number | null): Consent {
  if (state.phase !== 'SHOWN') return refresh(state, call, now);
  return isCurrent(state.quote, call, now) ? { phase: 'AGREED', quote: state.quote } : idle;
}

/** 지금 보내도 되면 보내는 중 상태, 아니면 null. */
export const send = (state: Consent, call: Latest | null, now: number | null): Consent | null =>
  state.phase === 'AGREED' && isCurrent(state.quote, call, now) ? { phase: 'SENDING', quote: state.quote } : null;

/** sent는 send가 돌려준 그 상태다. 그 뒤에 새로 보냈다면 이전 결과는 버린다. */
export const lost = (state: Consent, sent: Consent): Consent =>
  state === sent && state.phase === 'SENDING' ? { phase: 'RECHECK', quote: state.quote } : state;

export const rejected = (state: Consent, sent: Consent): Consent => (state === sent && state.phase === 'SENDING' ? idle : state);

/**
 * 원 호출과 후속 연결을 다시 조회한 결과. asked는 조회를 시작할 때의 상태다. 아직 알 수 없으면 null이고,
 * 안 됐으면 새 견적부터 다시 받는다.
 */
export function rechecked(state: Consent, asked: Consent, isConverted: boolean | null): Consent {
  if (state !== asked || state.phase !== 'RECHECK' || isConverted === null) return state;
  return isConverted ? { phase: 'DONE', quote: state.quote } : idle;
}
