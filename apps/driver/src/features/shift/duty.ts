import { ApiError, type Api } from '@moata/shared/src/api.ts';
import type { Watch } from '@moata/shared/src/deadline.ts';
import { createSequence, isStateEvent, type StreamEvent } from '@moata/shared/src/sequence.ts';
import { createSynced } from '@moata/shared/src/synced.ts';

import type { Vehicle } from '../application/documents.ts';
import type { Measured } from '../location/start.ts';

export type DutyStatus = 'OFFLINE' | 'ONLINE' | 'ASSIGNED' | 'ON_TRIP';
export type Me = {
  driver_id: string;
  name: string;
  account_status: string;
  approval_status: string;
  is_pool_dispatch_enabled: boolean;
  vehicle: (Vehicle & { vehicle_id: string; model: string | null; color: string | null }) | null;
  shift: { shift_id: string; vehicle_id: string; duty_status: DutyStatus; online_at: string } | null;
};
/** 배정 요청과 운행의 내용은 배차 화면이 읽는다. 근무는 있는지만 본다. */
/** `shift_id`는 서버가 줄 때만 있다. */
export type Current = { shift_id?: string | null; server_time: string; duty_status: DutyStatus; state_version: number | null; pending_request: object | null; trip: object | null };
type DutyState = { me: Me | null; current: Current | null; error: string; locationProblem: string };
export type Duty = ReturnType<typeof createDuty>;

const ERROR_RETRY_MS = 5000;
const EVERY_MS: Record<DutyStatus, number | null> = { OFFLINE: null, ONLINE: 5000, ASSIGNED: 10_000, ON_TRIP: 10_000 };

/** 알림을 놓쳐도 근무 상태가 맞도록 다시 조회할 간격. */
export const watchOf = ({ current, error }: Pick<DutyState, 'current' | 'error'>): Watch => ({ every: error ? ERROR_RETRY_MS : EVERY_MS[current?.duty_status ?? 'OFFLINE'], deadline: null });

export function blockReason({ account_status, approval_status, vehicle }: Me): string {
  if (account_status === 'SUSPENDED') return '이용이 정지된 계정이에요. 고객센터에 문의해 주세요.';
  if (account_status !== 'ACTIVE' || approval_status !== 'APPROVED') return '심사를 통과한 뒤에 영업을 시작할 수 있어요.';
  return vehicle ? '' : '등록된 차량이 없어요. 차량을 먼저 등록해 주세요.';
}

const unstable = () => new ApiError(0, 'UNSTABLE', '영업 상태를 확인하지 못했어요. 잠시 후 다시 확인할게요.');

/** 서버의 근무 ID 제약(`text(50)`)과 같다. */
export const isShiftId = (id: unknown) => typeof id === 'string' && !!id.trim() && [...id].length <= 50 && !id.includes('\0');

const isWorking = (status: unknown) => status === 'ONLINE' || status === 'ASSIGNED' || status === 'ON_TRIP';

/** 기사의 근무. 이벤트는 다시 조회할 계기로만 쓴다. */
export function createDuty(request: Api['request']) {
  const sequence = createSequence();
  const ended = new Set<string>(); // 끝난 것이 확인된 근무
  let ending: { shift: string; driver?: string } | undefined; // 종료를 보냈고 결과를 아직 확정하지 못한 근무
  let starting: Promise<void> | null = null;

  async function read(isCurrent: () => boolean) {
    const get = async <T>(path: string) => {
      try {
        return await request<T>('GET', path);
      } catch (e) {
        if (e instanceof ApiError && [403, 404].includes(e.status) && isCurrent()) store.set({ me: null, current: null });
        throw e;
      }
    };
    for (let left = 2; ; left--) {
      const me = await get<Me>('/driver/auth/me');
      // 종료가 확인된 근무는 늦은 조회로 위치 보고를 다시 켜지 않는다.
      if (me.shift && ended.has(me.shift.shift_id)) throw unstable();
      // 종료를 확정하기 전에는 같은 기사의 완전한 응답만 쓴다. `shift: null`만 '근무 없음'이다.
      if (ending && (me.driver_id !== ending.driver ||
          (me.shift !== null && !(isShiftId(me.shift?.shift_id) && isWorking(me.shift.duty_status))))) throw unstable();
      const before = store.get().me?.shift;
      if (before && before.shift_id !== me.shift?.shift_id && isCurrent()) store.set({ me, current: null });
      const current = await get<Current>('/driver/dispatch/current');
      // 어긋난 '영업 전'은 새 영업을 열고, 어긋난 새 근무는 종료로 잘못 확정한다. 둘 다 반영하지 않는다.
      const isOff = current.duty_status === 'OFFLINE';
      if (ending && (isOff
        ? me.shift || current.shift_id !== null || current.trip !== null || current.pending_request !== null
        : !isWorking(current.duty_status) || (me.shift && me.shift.shift_id !== ending.shift && me.shift.shift_id !== current.shift_id))) {
        if (!left) throw unstable();
        continue;
      }
      if (me.shift && current.duty_status !== 'OFFLINE' && current.shift_id !== undefined && current.shift_id !== me.shift.shift_id) {
        if (isCurrent()) store.set({ current: null }); // 다른 근무의 순번을 내 근무에 섞지 않는다
        if (!left) throw unstable();
        continue;
      }
      const isBehind = !!me.shift && (current.state_version ?? 0) < sequence.latest('SHIFT', me.shift.shift_id);
      if (!!me.shift === (current.duty_status !== 'OFFLINE') && !isBehind) return { me, current };
      if (current.duty_status === 'OFFLINE' && isCurrent()) store.set({ me: { ...me, shift: null }, current }); // 뒤에 읽은 쪽이 새것이다
      if (!left) throw unstable();
    }
  }

  const store = createSynced({ me: null, current: null, error: '', locationProblem: '' } as DutyState, read, ({ me, current }) => {
    if (ending && me.shift?.shift_id !== ending.shift) {
      ended.add(ending.shift);
      ending = undefined;
    }
    if (me.shift && current.state_version !== null) sequence.read('SHIFT', me.shift.shift_id, current.state_version);
    store.set({ me, current });
  });
  const { get, load, settled } = store;

  function checkReady() {
    const { me } = get();
    const reason = me ? blockReason(me) : '기사 정보를 불러온 뒤에 시작할 수 있어요.';
    if (reason) throw new ApiError(0, 'NOT_READY', reason);
  }

  async function startShift(measure: () => Promise<Measured>) {
    checkReady();
    const { place, isFresh } = await measure();
    if (!store.isOpen() || get().me?.shift) return; // 위치를 재는 동안 로그아웃했거나 근무가 생겼다
    checkReady();
    const canResend = () => {
      const { me } = get();
      return store.isOpen() && !!me && !me.shift && !blockReason(me) && isFresh();
    };
    const failure = await request('POST', '/driver/shifts', { body: place, canResend }).then(() => null, (e: unknown) => e);
    await load();
    await settled();
    if (!failure || get().me?.shift) return;
    if (!(failure instanceof ApiError) || failure.code !== 'NOT_RESENT') throw failure;
    checkReady();
    throw new ApiError(0, 'NO_LOCATION', '위치를 다시 확인해야 해요. 한 번 더 눌러 주세요.');
  }

  return {
    ...store,
    beginEnd(shiftId: string) {
      ending = { shift: shiftId, driver: get().me?.driver_id };
    },
    confirmEnd(shiftId: string) {
      if (!store.isOpen()) return;
      ended.add(shiftId);
      const { me } = get();
      if (me?.shift?.shift_id !== shiftId) return;
      store.set({ me: { ...me, shift: null }, current: null });
    },
    /** 근무를 연다. `measure`는 지금 위치를 재고, 재지 못하면 이유를 담아 실패해야 한다. */
    start: async (measure: () => Promise<Measured>) => {
      if (get().me?.shift) return;
      await (starting ??= startShift(measure).finally(() => (starting = null)));
    },
    onEvent(event: StreamEvent) {
      const shiftId = get().me?.shift?.shift_id;
      if (event.type === 'sys.ping') {
        if (shiftId && Number.isInteger(event.state_version) && event.state_version! > sequence.latest('SHIFT', shiftId)) void load();
        return;
      }
      if (event.type !== 'auth.ok' && !/^(dispatch|group|boarding|pickup)\./.test(event.type)) return;
      if (!isStateEvent(event) || sequence.isNew(event)) void load();
    },
  };
}
