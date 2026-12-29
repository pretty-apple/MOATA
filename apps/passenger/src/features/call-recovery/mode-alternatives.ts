import type { CallDetail } from './recovery.ts';

type Mode = CallDetail['mode'];
/** 화면에 나란히 보일 대안의 앱 내부 값. 모르는 비용·시간·기한은 null이다. 서버 형식과의 대응은 계약 확정 뒤 잇는다. */
export type Option = { mode: Mode; fareKrw: number | null; seconds: number | null; expiresAt: string | null };
/** 조회를 시작할 때의 로그인과 호출. */
export type Target = { session: number; callId: string; version: number; mode: Mode };
/** 지금의 호출. canCompare는 취소·제안 대기가 없고 서버가 비교를 허용한 대기 상태인지다. 로그아웃이면 null. */
type Latest = (Pick<CallDetail, 'call_id' | 'state_version' | 'mode' | 'trip_id'> & { session: number; canCompare: boolean }) | null;
/** request는 보이는 목록의 조회 번호다. 선택할 때 그대로 넘긴다. */
export type View = { kind: 'IDLE' | 'LOADING' | 'ERROR' | 'EMPTY' | 'READY'; options: Option[]; request?: number };

const MODES: readonly Mode[] = ['SOLO', 'PARTY_ONLY', 'EXTERNAL_POOL'];
const amount = (value: number | null) => (value !== null && Number.isFinite(value) && value >= 0 ? value : null);
/** 시간대가 있는 ISO 일시이고 실제 있는 날짜인지. */
function isTime(at: unknown) {
  const found = typeof at === 'string' && /^(\d{4}-\d\d-\d\d)T([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$/.exec(at);
  const day = found && new Date(found[1] + 'T00:00:00Z');
  return !!day && !Number.isNaN(day.getTime()) && day.toISOString().slice(0, 10) === found[1];
}
const isOpen = ({ expiresAt }: Option, now: number | null) =>
  expiresAt === null || (now !== null && isTime(expiresAt) && now < Date.parse(expiresAt));
const isKnown = ({ callId, version }: Target) => typeof callId === 'string' && !!callId.trim() && Number.isSafeInteger(version) && version >= 0;

/** 읽기 전용 대안 목록. 가장 최근 조회의 답만 쓰고, 호출이 바뀌면 버린다. 호출을 바꾸는 요청은 하지 않는다. */
export function createAlternatives() {
  let generation = 0;
  let target: Target | null = null;
  let result: Option[] | 'LOADING' | 'ERROR' = 'LOADING';
  let isPicked = false;

  function view(call: Latest, now: number | null): View {
    const isSame = !!target && isKnown(target) && !!call && call.canCompare === true && call.session === target.session &&
      call.call_id === target.callId && call.state_version === target.version && call.mode === target.mode && call.trip_id === null;
    if (!isSame) {
      // 한 번 어긋난 조회는 되살리지 않는다. 가는 중인 답도 함께 버린다.
      if (target) generation++;
      target = null;
      return { kind: 'IDLE', options: [] };
    }
    if (typeof result === 'string') return { kind: result, options: [] };
    const options = result.filter((option) => isOpen(option, now)).map((option) => ({ ...option }));
    return options.length ? { kind: 'READY', options, request: generation } : { kind: 'EMPTY', options };
  }

  return {
    view,
    /** 조회 직전에 부른다. 돌려준 번호를 답과 함께 넘긴다. */
    begin(next: Target) {
      target = { ...next };
      result = 'LOADING';
      isPicked = false;
      return ++generation;
    },
    receive(request: number, options: Option[], now: number | null) {
      if (request !== generation || !target) return;
      const current = target.mode;
      const byMode = new Map<Mode, Option>();
      for (const { mode, fareKrw, seconds, expiresAt } of options) {
        const option = { mode, fareKrw: amount(fareKrw), seconds: amount(seconds), expiresAt };
        if (MODES.includes(mode) && mode !== current && !byMode.has(mode) && isOpen(option, now)) byMode.set(mode, option);
      }
      result = [...byMode.values()];
    },
    fail(request: number) {
      if (request === generation) result = 'ERROR';
    },
    /** 확인 화면에 넘길 값. 조회마다 한 번만 준다. 지금 보이지 않는 대안이거나 이전 목록의 선택이면 null. */
    pick(request: number, mode: Mode, call: Latest, now: number | null) {
      if (request !== generation) return null; // 이전 목록의 지난 호출로 새 조회를 판정하지 않는다
      const shown = view(call, now);
      if (isPicked || shown.request !== request || !target || !shown.options.some((option) => option.mode === mode)) return null;
      isPicked = true;
      return { callId: target.callId, version: target.version, mode };
    },
  };
}
