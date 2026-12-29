import { decide, type CallDetail, type Current, type View } from '../call-recovery/recovery.ts';
import { recoveryBody, type Recovery } from './actions.ts';

/** GET recovery-options 응답. 서버는 운행 ID도 함께 준다. */
export type Offer = Recovery & { trip_id: string };
/** 누른 화면이 보여 주던 호출. */
export type Shown = { callId: string; tripId: string; version: number };
export type Command = Shown & { key: string; body: ReturnType<typeof recoveryBody> };

/** 저장됐다고 볼 수 있는 진행 중 호출 상태. 계약(#295)이 정해지기 전의 다른 값은 결과를 모르는 것으로 남긴다. */
const SAVED_STATUSES = ['REQUESTED', 'PROVISIONAL', 'CONFIRMED'];
const isId = (id: unknown) => typeof id === 'string' && !!id.trim();
const isVersion = (version: unknown) => Number.isSafeInteger(version) && (version as number) >= 0;

/** 시간대가 있는 ISO 일시이고 실제 있는 날짜인지. */
function isTime(at: unknown) {
  const found = typeof at === 'string' && /^(\d{4}-\d\d-\d\d)T([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$/.exec(at);
  const day = found && new Date(found[1] + 'T00:00:00Z');
  return !!day && !Number.isNaN(day.getTime()) && day.toISOString().slice(0, 10) === found[1];
}

/** 화면과 응답이 같은 호출·운행·버전을 가리키는지. */
const isSameRide = (data: Offer, { callId, tripId, version }: Shown) =>
  isId(callId) && isId(tripId) && isVersion(version) && data.call_id === callId && data.trip_id === tripId && data.state_version === version;

/**
 * 재탐색을 고를 수 있으면 보낼 본문, 아니면 null.
 * 대표가 아니면 서버가 선택지를 주지 않으므로 REMATCH가 있는지가 대표 판정이기도 하다.
 */
export function rematchBody(data: Offer, shown: Shown, now: number | null) {
  if (!isSameRide(data, shown) || !Array.isArray(data.options)) return null;
  if (data.decide_by !== null && !isTime(data.decide_by)) return null;
  try {
    return recoveryBody(data, 'REMATCH', now);
  } catch {
    return null;
  }
}

/** 한 번에 한 선택만 내보낸다. 결과를 모르는 선택은 같은 호출·운행·버전에서 같은 키로 다시 준다. */
export function createRematchChoice(newKey: () => string) {
  type Sent = { command: Command; status: 'SENDING' | 'UNKNOWN' | 'DONE' };
  const calls = new Map<string, Sent>(); // 호출마다 마지막 선택
  const seen = new Map<string, Shown>(); // 호출마다 본 가장 높은 버전. 거절로 키를 버려도 남긴다
  /** 지금 가고 있는 바로 그 시도의 결과인지. 재시도하면 같은 키여도 다른 시도다. */
  const isSending = (command: Command) => calls.get(command.callId)?.status === 'SENDING' && calls.get(command.callId)?.command === command;

  return {
    pick(data: Offer, shown: Shown, now: number | null): Command | null {
      if (!isSameRide(data, shown)) return null;
      const top = seen.get(shown.callId);
      // 더 낮은 버전이거나 같은 버전인데 운행이 다르면 옛 화면이다
      if (top && (shown.version < top.version || (shown.version === top.version && shown.tripId !== top.tripId))) return null;
      seen.set(shown.callId, { ...shown }); // 지금 고를 수 없어도 확인한 버전은 남긴다
      const body = rematchBody(data, shown, now);
      if (!body || [...calls.values()].some(({ status }) => status === 'SENDING')) return null;
      const last = calls.get(shown.callId);
      const kept = last && last.command.version === shown.version ? last : null;
      if (kept?.status === 'DONE') return null;
      const command = kept ? { ...kept.command } : { ...shown, key: newKey(), body };
      calls.set(shown.callId, { command, status: 'SENDING' });
      return command;
    },
    /** 통신 실패처럼 저장됐는지 모른다. */
    unknown(command: Command) {
      if (isSending(command)) calls.set(command.callId, { command, status: 'UNKNOWN' });
    },
    /** 서버가 저장하지 않았다고 확실히 답했다. */
    rejected(command: Command) {
      if (isSending(command)) calls.delete(command.callId);
    },
    /** 응답이 보낸 선택과 맞으면 true. 맞지 않으면 결과를 모르는 것으로 남긴다. */
    done(command: Command, result: unknown) {
      // 서버 응답에는 상태 버전이 없다. 운행 ID는 왔을 때만 대조한다
      const saved = result as { call_id?: unknown; trip_id?: unknown; decision?: unknown; call_status?: unknown } | null;
      const isSaved = saved?.call_id === command.callId && saved.decision === 'REMATCH' &&
        SAVED_STATUSES.includes(saved.call_status as string) && (saved.trip_id === undefined || saved.trip_id === command.tripId);
      if (!isSaved) {
        this.unknown(command);
        return false;
      }
      // 이전 시도의 늦은 성공도 같은 키의 저장이다
      if (calls.get(command.callId)?.command.key !== command.key) return false;
      calls.set(command.callId, { command, status: 'DONE' });
      return true;
    },
  };
}

/** 재탐색이 받아들여진 뒤 열 화면. 접수만으로는 이전 운행의 차량·연락을 다시 보이지 않는다. */
export function afterRematch(detail: CallDetail, current: Current | null, oldTripId: string, latest?: number): View {
  const view = decide(detail, current, latest);
  const isUnclear = !isId(oldTripId) || !isId(detail.call_id) || !isVersion(detail.state_version) ||
    ('tripId' in view && (view.tripId === oldTripId || !isId(view.tripId))) ||
    (view.stage === 'PROPOSAL' && (!isId(view.proposalId) || !isTime(view.expiresAt)));
  return isUnclear ? { stage: 'RECHECK', callId: detail.call_id } : view;
}
