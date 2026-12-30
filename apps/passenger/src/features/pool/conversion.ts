import type { ConversionBody, ConversionEstimate, ConversionReceipt, ConvertedCall, TargetMode } from './api';
import {
  comparisonOf, earliest, isAmount, isRouteOf, isSameTime, timeOf, type Comparison, type ComparisonState, type Offer, type ReadComparison,
} from './comparison.ts';
import { failureOf, isRefused, isUnsure, routeId } from './state.ts';

export { MODE_TEXT } from './comparison.ts';

// 배차가 전환을 이어받기 전에는 서버가 새 전환을 받지 않는다. 그때까지 예상 금액만 보여 주고 보내지 않는다
export const CAN_SUBMIT = false;

export const NOTICE = {
  dropped: '호출 상태가 바뀌어 앞의 금액은 쓸 수 없어요. 다시 확인해 주세요.',
  raised: '예상 금액이 바뀌었어요. 새 금액을 확인하고 다시 동의해 주세요.',
  unsupported: '이 호출은 방식을 바꿀 수 없어요.',
  left: '화면을 떠나 있는 동안 앞의 금액을 지웠어요. 다시 확인해 주세요.',
  expired: '비교한 내용의 유효 시간이 지났어요. 다시 비교해 주세요.',
  late: '받은 금액의 유효 시간이 이미 지났어요. 다시 확인해 주세요.',
  reloaded: '호출을 다시 확인하느라 앞의 금액을 지웠어요. 다시 확인해 주세요.',
  unsent: '보내기 전에 화면이나 호출 상태가 바뀌어 요청을 보내지 않았어요. 다시 확인해 주세요.',
  changed: '비교할 때와 예상 금액이나 경로가 달라졌어요. 새 내용을 확인해 주세요.',
};

// version은 견적을 보여 줄 때 화면이 보고 있던 호출의 상태 순번이고, headcount는 견적을 물을 때의 인원이다
// waitLimitAt은 그 호출의 최초 절대 대기 마감이고, endsAt은 그 마감과 견적의 기한 가운데 이른 쪽이다. 동의와 제출은 endsAt까지만 된다
// 받은 그대로 복사해 얼린다. 동의는 이 객체 하나에만 붙으므로 금액, 경로, 기한 가운데 하나라도 다른 견적에는 이어지지 않는다
export type ShownQuote = Readonly<{ estimate: Readonly<ConversionEstimate>; version: number; headcount: number; waitLimitAt: string; endsAt: string }>;
// isExpired는 보여 준 견적이 끝났다는 표시다. 시계가 되돌아와도 풀리지 않는다
export type ConversionState = {
  quote: ShownQuote | null; isAgreed: boolean; isExpired: boolean; isUnconfirmed: boolean; busy: boolean; notice: string; error: string;
  comparison: ComparisonState;
};

type ConversionApi = {
  call: () => Promise<ConvertedCall>;
  estimate: (mode: TargetMode) => Promise<ConversionEstimate>;
  convert: (body: ConversionBody, key: string, canResend?: () => boolean) => Promise<ConversionReceipt>;
  compare?: ReadComparison | null; // 없으면 금액 조회만 한다
  now: () => number | null; // 서버 시각. 아직 모르면 null이다
  top: () => number; // 이 호출에서 본 가장 높은 순번
};
// isActive는 보낸 로그인 그대로 이 화면을 보고 있는지다
type Listeners = { isActive: () => boolean; onChange: () => void; onConverted: (callId: string) => void };
// 화면이 보고 있는, 지금 바꿀 수 있는 호출. 같은 순번으로 돌아와도 새 객체라 앞의 조회와 섞이지 않는다
type View = { version: number; waitLimitAt: string | null };
// at은 처음 보낸 화면이다. 결과를 다시 물어도 바뀌지 않는다
type Sent = { key: string; body: ConversionBody; at: View };

const IDLE: ComparisonState = { type: 'IDLE' };
const CLEAR = { quote: null, isAgreed: false, isExpired: false, notice: '', error: '', comparison: IDLE };

// 외부 동승은 두 명까지다. 혼자면 혼자 타기로, 둘이면 일행끼리만 타기로만 바꿀 수 있다
export const targetOf = (headcount: number): TargetMode | null => (headcount === 1 ? 'SOLO' : headcount === 2 ? 'PARTY_ONLY' : null);

export function isEstimateOf(e: ConversionEstimate | null | undefined, mode: TargetMode): e is ConversionEstimate {
  if (!e || e.target_mode !== mode || typeof e.quote_id !== 'string' || !/^cq_[0-9a-f]{32}$/.test(e.quote_id)) return false;
  if (!(timeOf(e.calculated_at) <= timeOf(e.expires_at))) return false; // 둘 중 하나라도 읽을 수 없으면 거짓이다
  const { total_fare_estimate_krw: total, my_fare_estimate_krw: mine } = e;
  if (!isAmount(total) || !isAmount(mine) || mine > total) return false;
  return isRouteOf(mode, e.route_plan_id, e.route_version) && (mode !== 'SOLO' || mine === total);
}

const isSameOffer = (e: ConversionEstimate, offer: Offer): boolean =>
  e.total_fare_estimate_krw === offer.fareKrw && e.route_plan_id === offer.routePlanId && e.route_version === offer.routeVersion;

// 상세가 화면이 보던 그대로인 호출이다. 취소되거나 배정됐거나 마감이 바뀌었으면 순번이 같아도 아니다
const isSeenCall = (call: ConvertedCall, callId: string, at: View): boolean =>
  call.call_id === callId && call.mode === 'EXTERNAL_POOL' && call.status === 'REQUESTED' && call.trip_id === null && call.state_version === at.version &&
  isSameTime(call.wait_limit_at, at.waitLimitAt);

const isRefusedAs = (e: unknown, code: string): boolean => isRefused(e) && e instanceof Error && 'code' in e && e.code === code;

const bodyOf = (e: ConversionEstimate): ConversionBody => ({
  target_mode: e.target_mode, ...(e.route_plan_id === null ? {} : { route_plan_id: e.route_plan_id }),
  confirmed_fare_estimate_krw: e.total_fare_estimate_krw, quote_id: e.quote_id,
});

// 보여 주는 견적과, 결과를 모르는 전환 한 건(키와 본문)을 따로 둔다.
// 견적과 동의는 호출이 조금이라도 바뀌면 버린다. 결과를 모르는 전환은 원호출이 끝나 화면이 바뀌어도 남겨 처음 키와 본문 그대로 다시 묻는다.
// 이미 전환됐다면 서버가 첫 응답을 다시 주고, 아니라면 서버가 견적과 금액을 처음부터 다시 확인한다
// 혜택 화면 등으로 떠난 사이 전환이 끝나면 새 호출을 기억만 해 두고, 돌아왔을 때 한 번 연다
// 버튼은 그릴 때 보던 견적이나 비교(shown)와 그린 상태(screen)를 함께 넘긴다. 지금 것과 다르면 낡은 화면에서 누른 것이라 쓰지 않는다
// 보던 호출이 바뀌면 지울 것이 없어도 상태를 새 객체로 바꾼다. 견적도 비교도 없던 화면의 버튼까지 낡은 것으로 가려진다
export function createConversion(api: ConversionApi, callId: string, newKey: () => string, { isActive, onChange, onConverted }: Listeners, isOpen = CAN_SUBMIT) {
  let state: ConversionState = { ...CLEAR, isUnconfirmed: false, busy: false };
  let unconfirmed: Sent | null = null;
  let converted: string | null = null;
  let view: View | null = null;
  let ended: ShownQuote | null = null; // 끝난 것을 한 번이라도 본 견적
  let reading: object | null = null; // 진행 중인 조회 한 번. 밀려난 조회의 답, 오류, 마무리는 지금 화면에 쓰지 않는다
  const listeners = new Set<() => void>();

  const put = (change: Partial<ConversionState>) => {
    state = { ...state, ...change };
    listeners.forEach((listener) => listener());
  };
  const isLatest = (at: View) => isActive() && api.top() <= at.version;
  const isLive = (until: string) => {
    const now = api.now();
    return now !== null && now < timeOf(until);
  };
  // 기한이 지났거나 서버 시각을 모르는 때를 한 번이라도 거친 견적은 시계가 되돌아와도 다시 쓰지 않는다
  const isUsable = (quote: ShownQuote) => {
    if (quote !== ended && isLive(quote.endsAt)) return true;
    ended = quote;
    return false;
  };
  const canRead = () => view !== null && !state.busy && !unconfirmed && converted === null && isLatest(view);
  const canAgree = () => isOpen && canRead() && !!state.quote && view?.version === state.quote.version && isUsable(state.quote);
  const canSubmit = () => canAgree() && state.isAgreed;
  const openConverted = () => {
    if (converted === null || !isActive()) return;
    const next = converted;
    converted = null;
    onConverted(next);
  };

  // 보던 견적, 비교, 동의와 진행 중이던 조회를 버린다. 보낸 전환과 그 진행 표시는 건드리지 않는다
  const drop = (notice: string) => {
    const wasReading = reading !== null;
    const { type } = state.comparison;
    reading = null;
    if (!wasReading && !state.quote && type === 'IDLE') return put({});
    const wasUsed = wasReading || !!state.quote || type === 'READY' || type === 'EMPTY';
    put({ ...CLEAR, notice: wasUsed ? notice : state.notice, ...(wasReading ? { busy: false } : {}) });
  };

  // 기한이 지난 동의와 비교를 버린다. 지난 견적은 다시 확인할 수 있게 '끝남'으로 남긴다. 바뀔 것이 없으면 알리지 않는다
  const expire = () => {
    if (state.quote && !isUsable(state.quote) && (state.isAgreed || !state.isExpired)) put({ isAgreed: false, isExpired: true });
    const { comparison } = state;
    if ((comparison.type === 'READY' || comparison.type === 'EMPTY') && !isLive(comparison.value.endsAt)) put({ comparison: IDLE, notice: NOTICE.expired });
  };

  async function read(work: (at: View, isCurrent: () => boolean) => Promise<void>, failed: (message: string) => Partial<ConversionState>): Promise<void> {
    const at = view;
    if (!at || !isLatest(at)) return;
    const mine = {};
    const isCurrent = () => reading === mine && isLatest(at);
    reading = mine;
    put({ busy: true });
    try {
      await work(at, isCurrent);
    } catch (e) {
      if (isCurrent()) {
        put(failed(failureOf(e).message));
        if (isUnsure(e)) onChange();
      }
    } finally {
      if (reading === mine) {
        reading = null;
        put({ busy: false, ...(state.comparison.type === 'LOADING' ? { comparison: IDLE } : {}) });
      }
    }
  }

  // 견적과 비교 모두 호출 상세로 인원, 순번, 상태, 마감을 확인한 뒤에만 묻는다
  async function readTarget(at: View, isCurrent: () => boolean): Promise<{ mode: TargetMode; headcount: number; waitLimitAt: string } | null> {
    const call = await api.call();
    if (!isCurrent()) return null;
    if (at.waitLimitAt === null || !isSeenCall(call, callId, at)) {
      onChange(); // 화면이 보던 호출이 아니다. 새 상태를 받은 뒤 다시 누르게 한다
      put({ notice: NOTICE.dropped });
      return null;
    }
    const mode = targetOf(call.headcount);
    if (!mode) put({ notice: NOTICE.unsupported });
    return mode && { mode, headcount: call.headcount, waitLimitAt: at.waitLimitAt };
  }

  // offer는 비교에서 고른 방식이다. 견적이 그 내용과 다르면 알리고, 동의는 언제나 새 견적을 보고 다시 받는다
  const readQuote = (offer?: Offer) =>
    read(async (at, isCurrent) => {
      const target = await readTarget(at, isCurrent);
      if (!target) return;
      const { mode, headcount, waitLimitAt } = target;
      if (offer && (offer.mode !== mode || offer.headcount !== headcount)) return put({ notice: NOTICE.dropped });
      const estimate = await api.estimate(mode);
      if (!isCurrent()) return; // 늦게 온 견적은 바뀐 호출에 보여 주지 않는다
      if (!isEstimateOf(estimate, mode)) throw new Error('견적의 형식이 다르다');
      const endsAt = earliest(waitLimitAt, estimate.expires_at);
      if (!isLive(endsAt)) return put({ notice: NOTICE.late }); // 이미 끝났거나 끝났는지 알 수 없는 견적은 보여 주지 않는다
      const quote = Object.freeze({ estimate: Object.freeze({ ...estimate }), version: at.version, headcount, waitLimitAt, endsAt });
      put({ quote, isAgreed: false, isExpired: false, ...(offer && !isSameOffer(estimate, offer) ? { notice: NOTICE.changed } : {}) });
    }, (error) => ({ error }));

  const readComparison = (compare: ReadComparison) =>
    read(async (at, isCurrent) => {
      const target = await readTarget(at, isCurrent);
      if (!target) return;
      const basis = { callId, version: at.version, headcount: target.headcount, target: target.mode, waitLimitAt: target.waitLimitAt };
      const found = await compare({ ...basis });
      if (!isCurrent()) return;
      const value = comparisonOf(found, basis);
      if (!value) throw new Error('비교의 형식이 다르다');
      if (!isLive(value.endsAt)) return put({ comparison: IDLE, notice: NOTICE.expired });
      put({ comparison: { type: value.options.length ? 'READY' : 'EMPTY', value } });
    }, (message) => ({ comparison: { type: 'ERROR', message } }));

  // canResend는 처음 보낼 때만 준다. 결과를 다시 묻는 것은 화면이 바뀌었어도 처음 키와 본문 그대로 보낸다
  async function send({ key, body, at }: Sent, canResend?: () => boolean): Promise<void> {
    const settle = () => {
      unconfirmed = null;
      put({ isUnconfirmed: false });
    };
    let isRaised = false;
    put({ ...CLEAR, busy: true, isUnconfirmed: true });
    try {
      const receipt = await api.convert(body, key, canResend);
      const next = routeId(receipt?.call_id);
      // 이 호출에서 이어진 호출인지 알 수 없으면 성공으로 보지 않고 키와 본문을 남긴다
      const isMine = receipt?.previous_call_id === callId && receipt.mode === body.target_mode && receipt.status === 'REQUESTED';
      if (!next || next === callId || !isMine) throw new Error('전환 결과를 알 수 없다');
      converted = next;
      settle();
      openConverted();
    } catch (e) {
      if (isRefused(e)) settle();
      isRaised = isRefusedAs(e, 'FARE_ESTIMATE_CHANGED');
      if (isRaised) put({ notice: NOTICE.raised });
      else put(isRefusedAs(e, 'NOT_RESENT') ? { notice: NOTICE.unsent } : { error: failureOf(e).message });
      if (!isRaised && isUnsure(e)) onChange();
    } finally {
      put({ busy: false });
    }
    // 처음 보낸 화면을 그대로 보고 있을 때만 새 금액을 바로 조회한다. 떠났다 돌아온 화면에서는 사용자가 다시 누른다
    if (isRaised && view === at) await readQuote();
  }

  return {
    hasComparison: !!api.compare,
    get: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => void listeners.delete(listener);
    },
    // 화면이 보고 있는, 지금 바꿀 수 있는 호출의 순번과 최초 대기 마감. 바꿀 수 없거나 화면을 떠나면 null이다
    // 새 순번을 받기 전에 null을 거치므로, 거둔 까닭은 null일 때 남겨 두어야 다시 바꿀 수 있게 된 화면에 보인다
    follow(version: number | null, waitLimitAt: string | null = null): void {
      if (version === null ? view === null : view?.version === version && view.waitLimitAt === waitLimitAt) return;
      view = version === null ? null : { version, waitLimitAt };
      drop(NOTICE.dropped);
    },
    // 다른 화면이나 앱으로 떠날 때 부른다. 순번이 그대로여도 돌아온 화면에서 앞의 금액과 동의를 이어 쓰지 않는다
    leave(): void {
      view = view && { ...view };
      drop(NOTICE.left);
    },
    // 매칭을 다시 조회하거나 조건을 저장하기 시작할 때 부른다. 새 조회를 받아 다시 follow할 때까지 아무것도 묻거나 보내지 않는다
    suspend(): void {
      view = null;
      drop(NOTICE.reloaded);
    },
    async ask(shown: ShownQuote | null = state.quote, screen: ConversionState = state): Promise<void> {
      if (shown !== state.quote || screen !== state || !canRead()) return;
      put(CLEAR);
      await readQuote();
    },
    async compare(shown: ComparisonState = state.comparison, screen: ConversionState = state): Promise<void> {
      if (!api.compare || shown !== state.comparison || screen !== state || !canRead()) return;
      put({ ...CLEAR, comparison: { type: 'LOADING' } });
      await readComparison(api.compare);
    },
    // 비교에서 방식을 고르면 비교를 거두고 그 방식의 견적만 조회한다. 한 비교로는 한 번만 고를 수 있고, 전환은 보내지 않는다
    async pick(shown: Comparison, mode: TargetMode, screen: ConversionState = state): Promise<void> {
      if (state.comparison.type !== 'READY' || state.comparison.value !== shown || screen !== state || !canRead()) return;
      const offer = shown.options.find((one) => one.mode === mode);
      if (!offer) return;
      if (!isLive(shown.endsAt)) return expire();
      put(CLEAR);
      await readQuote(offer);
    },
    expire,
    canAgree,
    // 철회는 기한이 지났어도 받는다
    agree(isAgreed: boolean, shown: ShownQuote | null = state.quote, screen: ConversionState = state): void {
      if (!shown || shown !== state.quote || screen !== state) return;
      if (isAgreed && !canAgree()) return expire();
      put({ isAgreed });
    },
    close(shown: ShownQuote | null = state.quote, screen: ConversionState = state): void {
      if (shown === state.quote && screen === state && !state.busy) put(CLEAR);
    },
    canSubmit,
    async submit(shown: ShownQuote | null = state.quote, screen: ConversionState = state): Promise<void> {
      if (!shown || shown !== state.quote || screen !== state) return;
      const at = view;
      if (!at || !canSubmit()) return expire();
      unconfirmed = { key: newKey(), body: bodyOf(shown.estimate), at };
      // 토큰을 갱신하는 사이 화면, 호출, 기한, 로그인 가운데 하나라도 바뀌었으면 처음 요청도 다시 보내지 않는다
      await send(unconfirmed, () => view === at && isLatest(at) && isUsable(shown));
    },
    // 로그인이 바뀌었으면 앞 계정의 키와 본문을 새 계정으로 보내지 않는다
    async resend(screen: ConversionState = state): Promise<void> {
      if (unconfirmed && screen === state && !state.busy && isActive()) await send(unconfirmed);
    },
    // 화면에 돌아올 때마다 부른다
    resume: openConverted,
  };
}

export type Conversion = ReturnType<typeof createConversion>;
