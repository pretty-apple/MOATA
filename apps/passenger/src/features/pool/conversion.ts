import type { ConversionBody, ConversionEstimate, ConversionReceipt, ConvertedCall, TargetMode } from './api';
import { failureOf, isRefused, isUnsure, routeId } from './state.ts';

// 배차가 전환을 이어받기 전에는 서버가 새 전환을 받지 않는다. 그때까지 예상 금액만 보여 주고 보내지 않는다
export const CAN_SUBMIT = false;

export const MODE_TEXT: Record<TargetMode, string> = { SOLO: '혼자 타기', PARTY_ONLY: '일행끼리만 타기' };
export const NOTICE = {
  dropped: '호출 상태가 바뀌어 앞의 금액은 쓸 수 없어요. 다시 확인해 주세요.',
  raised: '예상 금액이 바뀌었어요. 새 금액을 확인하고 다시 동의해 주세요.',
  unsupported: '이 호출은 방식을 바꿀 수 없어요.',
};

// version은 견적을 보여 줄 때 화면이 보고 있던 호출의 상태 순번이다
export type ShownQuote = { estimate: ConversionEstimate; version: number };
export type ConversionState = { quote: ShownQuote | null; isAgreed: boolean; isUnconfirmed: boolean; busy: boolean; notice: string; error: string };

type ConversionApi = {
  call: () => Promise<ConvertedCall>;
  estimate: (mode: TargetMode) => Promise<ConversionEstimate>;
  convert: (body: ConversionBody, key: string) => Promise<ConversionReceipt>;
  now: () => number | null; // 서버 시각. 아직 모르면 null이다
  top: () => number; // 이 호출에서 본 가장 높은 순번
};
// isActive는 보낸 로그인 그대로 이 화면을 보고 있는지다
type Listeners = { isActive: () => boolean; onChange: () => void; onConverted: (callId: string) => void };

const isAmount = (value: unknown): value is number => Number.isSafeInteger(value) && Number(value) >= 0;

// 외부 동승은 두 명까지다. 혼자면 혼자 타기로, 둘이면 일행끼리만 타기로만 바꿀 수 있다
export const targetOf = (headcount: number): TargetMode | null => (headcount === 1 ? 'SOLO' : headcount === 2 ? 'PARTY_ONLY' : null);

export function isEstimateOf(e: ConversionEstimate | null | undefined, mode: TargetMode): e is ConversionEstimate {
  if (!e || e.target_mode !== mode || typeof e.quote_id !== 'string' || !/^cq_[0-9a-f]{32}$/.test(e.quote_id) || Number.isNaN(Date.parse(e.expires_at))) return false;
  const { total_fare_estimate_krw: total, my_fare_estimate_krw: mine } = e;
  if (!isAmount(total) || !isAmount(mine) || mine > total) return false;
  return mode === 'SOLO' ? mine === total && e.route_plan_id === null : routeId(e.route_plan_id) !== null;
}

const bodyOf = (e: ConversionEstimate): ConversionBody => ({
  target_mode: e.target_mode, ...(e.route_plan_id === null ? {} : { route_plan_id: e.route_plan_id }),
  confirmed_fare_estimate_krw: e.total_fare_estimate_krw, quote_id: e.quote_id,
});

// 보여 주는 견적과, 결과를 모르는 전환 한 건(키와 본문)을 따로 둔다.
// 견적과 동의는 호출이 조금이라도 바뀌면 버린다. 결과를 모르는 전환은 원호출이 끝나 화면이 바뀌어도 남겨 처음 키와 본문 그대로 다시 묻는다.
// 이미 전환됐다면 서버가 첫 응답을 다시 주고, 아니라면 서버가 견적과 금액을 처음부터 다시 확인한다
// 혜택 화면 등으로 떠난 사이 전환이 끝나면 새 호출을 기억만 해 두고, 돌아왔을 때 한 번 연다
export function createConversion(api: ConversionApi, callId: string, newKey: () => string, { isActive, onChange, onConverted }: Listeners, isOpen = CAN_SUBMIT) {
  let state: ConversionState = { quote: null, isAgreed: false, isUnconfirmed: false, busy: false, notice: '', error: '' };
  let unconfirmed: { key: string; body: ConversionBody } | null = null;
  let converted: string | null = null;
  let basis: number | null = null;
  const listeners = new Set<() => void>();

  const put = (change: Partial<ConversionState>) => {
    state = { ...state, ...change };
    listeners.forEach((listener) => listener());
  };
  const isCurrent = (version: number) => basis === version && api.top() <= version;
  const isLive = ({ expires_at }: ConversionEstimate) => {
    const now = api.now();
    return now !== null && now < Date.parse(expires_at);
  };
  const canAgree = () => isOpen && !state.busy && !unconfirmed && !!state.quote && isCurrent(state.quote.version) && isLive(state.quote.estimate);
  const canSubmit = () => canAgree() && state.isAgreed;
  const openConverted = () => {
    if (converted === null || !isActive()) return;
    const next = converted;
    converted = null;
    onConverted(next);
  };

  async function readQuote(version: number): Promise<void> {
    const call = await api.call();
    if (!isCurrent(version)) return;
    if (call.call_id !== callId || call.mode !== 'EXTERNAL_POOL' || call.state_version !== version) {
      onChange(); // 화면이 보던 호출이 아니다. 새 상태를 받은 뒤 다시 누르게 한다
      return put({ notice: NOTICE.dropped });
    }
    const mode = targetOf(call.headcount);
    if (!mode) return put({ notice: NOTICE.unsupported });
    const estimate = await api.estimate(mode);
    if (!isCurrent(version)) return; // 늦게 온 견적은 바뀐 호출에 보여 주지 않는다
    if (!isEstimateOf(estimate, mode)) throw new Error('견적의 형식이 다르다');
    put({ quote: { estimate, version } });
  }

  async function run(work: () => Promise<void>): Promise<void> {
    put({ busy: true, error: '' });
    try {
      await work();
    } catch (e) {
      put({ error: failureOf(e).message });
      if (isUnsure(e)) onChange();
    } finally {
      put({ busy: false });
    }
  }

  const send = ({ key, body }: { key: string; body: ConversionBody }) =>
    run(async () => {
      put({ quote: null, isAgreed: false, isUnconfirmed: true, notice: '' });
      const settle = () => {
        unconfirmed = null;
        put({ isUnconfirmed: false });
      };
      try {
        const receipt = await api.convert(body, key);
        const next = routeId(receipt?.call_id);
        // 이 호출에서 이어진 호출인지 알 수 없으면 성공으로 보지 않고 키와 본문을 남긴다
        const isMine = receipt?.previous_call_id === callId && receipt.mode === body.target_mode && receipt.status === 'REQUESTED';
        if (!next || next === callId || !isMine) throw new Error('전환 결과를 알 수 없다');
        converted = next;
        settle();
        openConverted();
      } catch (e) {
        if (!isRefused(e)) throw e;
        settle();
        if (!(e instanceof Error && 'code' in e && e.code === 'FARE_ESTIMATE_CHANGED')) throw e;
        put({ notice: NOTICE.raised });
        if (basis !== null) await readQuote(basis);
      }
    });

  return {
    get: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => void listeners.delete(listener);
    },
    // 화면이 보고 있는, 지금 바꿀 수 있는 호출의 순번. 바꿀 수 없거나 화면을 떠나면 null이다
    // 새 순번을 받기 전에 null을 거치므로, 거둔 까닭은 null일 때 남겨 두어야 다시 바꿀 수 있게 된 화면에 보인다
    follow(version: number | null): void {
      if (version === basis) return;
      basis = version;
      if (state.quote) put({ quote: null, isAgreed: false, notice: NOTICE.dropped });
    },
    async ask(): Promise<void> {
      const version = basis;
      if (version === null || state.busy || unconfirmed || converted || !isCurrent(version)) return;
      put({ quote: null, isAgreed: false, notice: '' });
      await run(() => readQuote(version));
    },
    canAgree,
    agree(isAgreed: boolean): void {
      if (canAgree()) put({ isAgreed });
    },
    close(): void {
      if (!state.busy) put({ quote: null, isAgreed: false, notice: '', error: '' });
    },
    canSubmit,
    async submit(): Promise<void> {
      if (!canSubmit()) return;
      unconfirmed = { key: newKey(), body: bodyOf(state.quote!.estimate) };
      await send(unconfirmed);
    },
    async resend(): Promise<void> {
      if (unconfirmed && !state.busy) await send(unconfirmed);
    },
    // 화면에 돌아올 때마다 부른다
    resume: openConverted,
  };
}

export type Conversion = ReturnType<typeof createConversion>;
