import { ApiError, type Api } from '@moata/shared/src/api.ts';
import { createKeys } from '@moata/shared/src/synced.ts';

import { isSameMe, type Me, type Ride, type Vehicle, type View } from './ride.ts';

type Options = { call_id: string; trip_id: string; state_version: number; situation: string; remaining_passenger_count: number; party_fare_cap_krw: number | null; options: string[] };
type Done = { call_id: string; trip_id: string; decision: string; representative_participant_id: string; state_version: number };
type Body = { decision: string; state_version: number; confirmed_headcount: number; confirmed_cap_krw: number | null };
type Pending = { key: string; body: Body; me: Me };
export type Notice = 'NONE' | 'OFFER' | 'WAITING' | 'UNKNOWN' | 'MINE' | 'SETTLED';
export type Confirm = { headcount: number; cap: number | null; vehicle: Vehicle };
export type TakeoverState = { notice: Notice; confirm: Confirm | null; isChanged: boolean; isBusy: boolean; isFailed: boolean; message: string };

const TAKE_OVER = 'TAKE_OVER_REPRESENTATIVE';
const EVERY_MS = 15_000;
const DENIED = [403, 404, 409];
const REFUSED = [400, ...DENIED];
const CHANGED = '상황이 바뀌었어요. 다시 확인해 주세요';
const WAIT = '기사님의 출발을 기다려 주세요';
const TEXT: Record<Exclude<Notice, 'NONE'>, { title: string; note?: string; button?: string }> = {
  OFFER: { title: '대표가 타지 않았어요', note: '일행 중 한 명이 대표를 이어받아야 출발할 수 있어요.', button: '대표 이어받기' },
  WAITING: { title: '기사님이 일행의 탑승을 확인하고 있어요' },
  UNKNOWN: { title: '처리됐는지 확인하지 못했어요', button: '다시 확인' },
  MINE: { title: '대표가 되었어요', note: WAIT },
  SETTLED: { title: '대표가 정해졌어요', note: WAIT },
};

const isSame = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
const isAbsent = (data: Options) => data.situation === 'REPRESENTATIVE_NO_SHOW';
const canTake = (data: Options | null): data is Options => !!data && isAbsent(data) && data.options.includes(TAKE_OVER);

export const noticeText = (notice: Notice) => (notice === 'NONE' ? null : TEXT[notice]);

export const capText = (cap: number | null) => (cap === null ? '요금 상한 없음' : `${cap.toLocaleString('ko-KR')}원`);

type Links = { request: Api['request']; callId: string; newKey: () => string; getView: () => View | null; recheck: () => Promise<unknown>; tick: () => number };

export function createTakeover({ request, callId, newKey, getView, recheck, tick }: Links) {
  const path = `/customer/calls/${encodeURIComponent(callId)}`;
  const keyOf = createKeys(newKey);
  const listeners = new Set<() => void>();
  let state: TakeoverState = { notice: 'NONE', confirm: null, isChanged: false, isBusy: false, isFailed: false, message: '' };
  let me: Me | null = null;
  let ride: Ride | null = null;
  let watched: string | null = null;
  let data: Options | null = null;
  let pending: Pending | null = null;
  let hasSeen = false;
  let isMine = false;
  let latest = 0;
  let isShown = false;
  let turn = 0;
  let isReading = false;
  let isWaiting = false;
  let denied = { key: '', until: -Infinity };
  let timer: ReturnType<typeof setTimeout> | undefined;

  function noticeOf(): Notice {
    if (!ride) return 'NONE';
    if (pending) return 'UNKNOWN';
    if (isMine) return 'MINE';
    if (!data) return 'NONE';
    if (isAbsent(data)) return canTake(data) ? 'OFFER' : 'WAITING';
    return hasSeen ? 'SETTLED' : 'NONE';
  }

  function set(patch: Partial<TakeoverState> = {}) {
    const next = { ...state, ...patch, notice: noticeOf() };
    if (isSame(next, state)) return;
    state = next;
    listeners.forEach((notify) => notify());
  }

  const confirmOf = (): Confirm | null => (ride && canTake(data) ? { headcount: data.remaining_passenger_count, cap: data.party_fare_cap_krw, vehicle: ride.vehicle } : null);

  function updateConfirm() {
    if (!state.confirm || pending) return set();
    const next = confirmOf();
    set({ confirm: next, isChanged: !!next && (state.isChanged || !isSame(next, state.confirm)) });
  }

  const stop = () => {
    turn++;
    isWaiting = false;
    clearTimeout(timer);
  };

  const plan = (wait: number) => {
    clearTimeout(timer);
    timer = setTimeout(() => void read(), wait);
  };

  function clear(patch: Partial<TakeoverState> = {}) {
    data = null;
    set({ confirm: null, isChanged: false, isFailed: false, ...patch });
  }

  function watch(key: string | null) {
    if (key === watched) return;
    const isStarting = watched === null;
    watched = key;
    if (key === null) {
      stop();
      return clear();
    }
    const wait = denied.key === key ? denied.until - tick() : 0;
    if (isStarting && wait > 0) plan(wait);
    else void read();
  }

  function follow() {
    const view = getView();
    if (view?.stage === 'LOADING' || view?.stage === 'CHECKING') {
      ride = null;
      watch(null);
      return set();
    }
    ride = view?.stage === 'BOARDING' && !view.ride.hasDeparted ? view.ride : null;
    if (!ride || !isSameMe(ride.me, me)) {
      me = ride?.me ?? null;
      pending = null;
      hasSeen = isMine = false;
      latest = 0;
      watch(null);
      clear({ isBusy: false, message: '' });
    }
    const isAsking = isShown && !!ride?.isBoarded && ride.passengers.some((p) => p.status === 'NO_SHOW');
    watch(isAsking ? JSON.stringify([ride!.me, ride!.passengers.map((p) => [p.participant_id, p.status])]) : null);
    updateConfirm();
  }

  function deny() {
    denied = { key: watched ?? '', until: tick() + EVERY_MS };
    clear();
    void recheck().catch(() => {});
  }

  function apply(next: Options) {
    if (next.call_id !== callId || next.trip_id !== me?.trip_id) return deny();
    if (next.state_version < latest) return set({ isFailed: false });
    latest = next.state_version;
    data = next;
    if (isAbsent(next)) {
      hasSeen = true;
      isMine = false;
    }
    set({ isFailed: false });
    updateConfirm();
  }

  async function read(): Promise<void> {
    if (watched === null) return;
    if (isReading) return void (isWaiting = true);
    plan(EVERY_MS);
    const mine = turn;
    const isCurrent = () => {
      follow();
      return mine === turn;
    };
    isReading = true;
    try {
      const next = await request<Options>('GET', `${path}/recovery-options`);
      if (isCurrent()) apply(next);
    } catch (e) {
      if (!isCurrent()) return;
      if (e instanceof ApiError && DENIED.includes(e.status)) deny();
      else set({ isFailed: true });
    } finally {
      isReading = false;
      if (isWaiting) {
        isWaiting = false;
        void read();
      }
    }
  }

  function finish(message: string) {
    pending = null;
    stop();
    clear({ isBusy: false, message });
    void read();
    void recheck().catch(() => {});
  }

  async function submit(mine: Pending): Promise<void> {
    const isCurrent = () => {
      follow();
      return pending === mine;
    };
    set({ isBusy: true, message: '' });
    try {
      const done = await request<Done>('POST', `${path}/recovery-decisions`, { body: mine.body, idempotencyKey: mine.key });
      if (!isCurrent()) return;
      const isDone = done.call_id === callId && done.trip_id === mine.me.trip_id && done.decision === TAKE_OVER && done.representative_participant_id === mine.me.participant_id;
      if (isDone) {
        hasSeen = isMine = true;
        latest = Math.max(latest, done.state_version);
      }
      finish(isDone ? '' : CHANGED);
    } catch (e) {
      if (!isCurrent()) return;
      if (e instanceof ApiError && REFUSED.includes(e.status)) finish(CHANGED);
      else set({ isBusy: false, confirm: null, isChanged: false });
    }
  }

  return {
    get: () => state,
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
    follow,
    show(next: boolean) {
      isShown = next;
      follow();
    },
    reload: () => void read(),
    open() {
      if (!pending) set({ confirm: confirmOf(), isChanged: false, message: '' });
    },
    close() {
      if (!state.isBusy) set({ confirm: null, isChanged: false });
    },
    async send(shown: Confirm): Promise<void> {
      if (pending || !ride || !canTake(data) || !isSame(shown, state.confirm)) return;
      const body = { decision: TAKE_OVER, state_version: data.state_version, confirmed_headcount: shown.headcount, confirmed_cap_krw: shown.cap };
      pending = { key: keyOf(`${path}/recovery-decisions`, body), body, me: ride.me };
      await submit(pending);
    },
    async retry(): Promise<void> {
      if (pending && ride && !state.isBusy) await submit(pending);
    },
  };
}
