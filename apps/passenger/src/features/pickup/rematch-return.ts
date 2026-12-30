import { decide, type CallDetail, type Current, type View } from '../call-recovery/recovery.ts';
import { isTime, recoveryBody, type Recovery } from './actions.ts';

/** GET recovery-options 응답. 서버는 운행 ID도 함께 준다. */
export type Offer = Recovery & { trip_id: string };
/** 누른 화면이 보여 주던 호출. */
export type Shown = { callId: string; tripId: string; version: number };
export type Command = Shown & { key: string; body: ReturnType<typeof recoveryBody> };

/** 저장됐다고 볼 수 있는 진행 중 호출 상태. 계약(#295)이 정해지기 전의 다른 값은 결과를 모르는 것으로 남긴다. */
const SAVED_STATUSES = ['REQUESTED', 'PROVISIONAL', 'CONFIRMED'];
const isId = (id: unknown) => typeof id === 'string' && !!id.trim();
const isVersion = (version: unknown) => Number.isSafeInteger(version) && (version as number) >= 0;

/** 화면과 응답이 같은 호출·운행·버전을 가리키는지. */
const isSameRide = (data: Offer, { callId, tripId, version }: Shown) =>
  isId(callId) && isId(tripId) && isVersion(version) && data.call_id === callId && data.trip_id === tripId && data.state_version === version;

/**
 * 재탐색을 고를 수 있으면 보낼 본문, 아니면 null. 기한과 요금 상한은 recoveryBody가 확인한다.
 * 대표가 아니면 서버가 선택지를 주지 않으므로 REMATCH가 있는지가 대표 판정이기도 하다.
 */
export function rematchBody(data: Offer, shown: Shown, now: number | null) {
  if (!isSameRide(data, shown) || !Array.isArray(data.options)) return null;
  try {
    return recoveryBody(data, 'REMATCH', now);
  } catch {
    return null;
  }
}

/** 한 번에 한 선택만 내보낸다. 결과를 모르는 선택은 같은 호출·운행·버전에서 같은 키로 다시 준다. */
export function createRematchChoice(newKey: () => string) {
  type Sent = { command: Command; status: 'SENDING' | 'UNKNOWN' | 'DONE'; isRetry: boolean };
  const calls = new Map<string, Sent>(); // 호출마다 마지막 선택
  const seen = new Map<string, Shown>(); // 호출마다 본 가장 높은 버전. 거절로 키를 버려도 남긴다
  const listeners = new Set<() => void>();
  const doneListeners = new Set<() => void>();
  const isDone = (callId: string) => calls.get(callId)?.status === 'DONE';
  /** 지금 가고 있는 바로 그 시도의 결과인지. 재시도하면 같은 키여도 다른 시도다. */
  const isSending = (command: Command) => calls.get(command.callId)?.status === 'SENDING' && calls.get(command.callId)?.command === command;

  /** 접수됐거나 결과를 모르는 선택. 이 선택의 운행은 다시 보이지 않는다. 미결을 다시 보내는 중에도 그렇다. */
  function heldOf(callId: string): Sent | null {
    const sent = calls.get(callId);
    return sent && (sent.status !== 'SENDING' || sent.isRetry) ? sent : null;
  }

  /** 이전 운행을 숨기거나 푸는 순간을 알린다. 보내는 사이 화면을 나갔다 와도 새 화면이 바로 따라온다. */
  function put(callId: string, sent: Sent | null) {
    const wasHeld = !!heldOf(callId);
    const wasDone = isDone(callId);
    if (sent) calls.set(callId, sent);
    else calls.delete(callId);
    if (wasHeld !== !!heldOf(callId)) listeners.forEach((notify) => notify());
    if (wasDone !== isDone(callId)) doneListeners.forEach((notify) => notify());
  }

  return {
    heldOf,
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
    /** 접수 여부가 바뀐 순간만 알린다. 미결을 다시 보내 접수되면 붙잡은 운행은 그대로라 subscribe는 알리지 않고, 배정도 다시 조회하지 않는다. */
    subscribeDone(notify: () => void) {
      doneListeners.add(notify);
      return () => void doneListeners.delete(notify);
    },
    /** 결과를 모르던 선택을 다시 보내는 중인지. */
    isRetry: (command: Command) => isSending(command) && !!calls.get(command.callId)?.isRetry,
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
      put(shown.callId, { command, status: 'SENDING', isRetry: !!kept });
      return command;
    },
    /** 통신 실패처럼 저장됐는지 모른다. */
    unknown(command: Command) {
      if (isSending(command)) put(command.callId, { command, status: 'UNKNOWN', isRetry: false });
    },
    /** 서버가 저장하지 않았다고 확실히 답했다. */
    rejected(command: Command) {
      if (isSending(command)) put(command.callId, null);
    },
    /**
     * 새로 읽은 선택지로 미결을 푼다. 이전 운행이 그대로인데 보낸 버전이 이미 지났거나 재탐색이 닫혔으면,
     * 그 선택은 저장되지 않았고 늦게 도착해도 서버가 거절한다. 아직 저장될 수 있으면 풀지 않는다.
     */
    settle({ call_id, trip_id, state_version, options }: Offer): boolean {
      const sent = calls.get(call_id);
      if (sent?.status !== 'UNKNOWN' || trip_id !== sent.command.tripId || !isVersion(state_version) || !Array.isArray(options)) return false;
      const { version } = sent.command;
      const isClosed = state_version > version || (state_version === version && !options.includes('REMATCH'));
      if (isClosed) put(call_id, null);
      return isClosed;
    },
    /** 같은 운행에서 남은 인원 출발이 저장됐다. 결과를 모르던 재탐색은 저장되지 않았고 버전도 지났다. */
    overruled(callId: string, tripId: string) {
      const sent = calls.get(callId);
      if (sent?.status === 'UNKNOWN' && sent.command.tripId === tripId) put(callId, null);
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
      put(command.callId, { command, status: 'DONE', isRetry: false });
      return true;
    },
  };
}

/**
 * 로그인마다 하나인 재탐색 선택. 조회 실패로 화면이 잠시 내려갔다 와도 결과를 모르는 선택의 키를 잃지 않고,
 * 로그인이 바뀌면 앞 계정의 선택을 버린다.
 */
export function createRematchChoices(newKey: () => string) {
  let held: { session: number; choice: ReturnType<typeof createRematchChoice> } | null = null;
  return (session: number) => {
    if (held?.session !== session) held = { session, choice: createRematchChoice(newKey) };
    return held.choice;
  };
}

/** 서버가 저장하지 않았다고 확실히 답한 오류인지. 통신 실패, 시간 초과, 서버 오류는 저장됐을 수 있다. */
export const isUnsaved = (status: number) => status >= 400 && status < 500 && status !== 408;

/**
 * 오류를 보고 선택을 버려도 되는지. 미결을 다시 보냈다면 서버가 같은 키를 찾아본 뒤 낸 409만 앞선 시도도 저장되지 않았다는 답이다.
 * 인증·횟수 제한이나 앱이 멈춘 재전송(NOT_RESENT)은 앞선 시도를 말해 주지 않는다.
 */
export const isRefused = ({ status, code }: { status: number; code: string }, isRetry: boolean) =>
  isRetry ? status === 409 && code !== 'NOT_RESENT' : isUnsaved(status);

/** 재탐색이 받아들여진 뒤 열 화면. 접수만으로는 이전 운행의 차량·연락을 다시 보이지 않는다. */
export function afterRematch(detail: CallDetail, current: Current | null, oldTripId: string, latest?: number): View {
  const view = decide(detail, current, latest);
  const isUnclear = !isId(oldTripId) || !isId(detail.call_id) || !isVersion(detail.state_version) ||
    ('tripId' in view && (view.tripId === oldTripId || !isId(view.tripId))) ||
    (view.stage === 'PROPOSAL' && (!isId(view.proposalId) || !isTime(view.expiresAt)));
  return isUnclear ? { stage: 'RECHECK', callId: detail.call_id } : view;
}
