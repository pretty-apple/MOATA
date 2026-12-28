import type { LimitChanges, LimitName, Limits, Preferences } from './api';

export const OPTIONS: Record<LimitName, number[]> = {
  walk_limit_minutes: [3, 5, 7, 8, 10],
  wait_limit_minutes: [5, 10, 15, 20],
  detour_limit_minutes: [3, 6, 10],
  max_size: [2, 3],
};
export const LIMITS = Object.keys(OPTIONS) as LimitName[];

export type Failed = { message: string; isFinal: boolean };

const statusOf = (e: unknown) => (e instanceof Error && 'status' in e ? Number(e.status) : 0);

// 서버가 처리하지 않겠다고 답한 것. 연결이 끊기거나 서버가 아프면 처리됐는지 알 수 없다
export function isRefused(e: unknown): boolean {
  const status = statusOf(e);
  return status >= 400 && status < 500 && status !== 408 && status !== 429;
}

// 볼 권한부터 사라졌을 수 있는 거절. 앞서 받은 내용도 더 보여 주지 않는다
export const isDenied = (e: unknown): boolean => [401, 403, 404].includes(statusOf(e));

export const failureOf = (e: unknown): Failed => ({
  message: e instanceof Error && 'status' in e ? e.message : '잠시 후 다시 시도해 주세요.',
  isFinal: isRefused(e),
});

// 토큰은 갱신할 때마다 바뀌지만 sid는 로그인할 때만 바뀐다
export function sessionKey(accessToken: string): string {
  try {
    const { sid } = JSON.parse(atob(accessToken.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
    return typeof sid === 'string' && sid ? sid : accessToken;
  } catch {
    return accessToken;
  }
}

export function createPendingKey(newKey: () => string) {
  let pending: { request: string; key: string } | null = null;
  let followed: string | null = null;
  return {
    keyFor(value: unknown): string {
      const request = JSON.stringify(value);
      if (pending?.request !== request) pending = { request, key: newKey() };
      return pending.key;
    },
    // 편집값이 그대로일 때만 같은 요청의 재시도다. 사용자가 고쳤거나 조회한 저장값이 따라잡아 편집값이 달라졌으면 다음 저장은 새 요청이다
    follow(draft: LimitChanges): void {
      const next = JSON.stringify(LIMITS.map((name) => draft[name] ?? null));
      if (next !== followed) pending = null;
      followed = next;
    },
    settle: () => void (pending = null),
  };
}

// 마지막에 시작한 조회만 화면에 쓴다. 밀려난 조회를 기다리던 쪽도 마지막 조회가 끝나야 풀린다
export function createLatest() {
  let turn = 0;
  let last: Promise<void> = Promise.resolve();
  return (work: (isLatest: () => boolean) => Promise<void>): Promise<void> => {
    const mine = ++turn;
    const isLatest = () => mine === turn;
    last = work(isLatest).then(() => (isLatest() ? undefined : last));
    return last;
  };
}

export function changedFields(saved: Limits, draft: LimitChanges): LimitChanges {
  return Object.fromEntries(LIMITS.filter((name) => draft[name] !== undefined && draft[name] !== saved[name]).map((name) => [name, draft[name]]));
}

// 저장값과 같은 값을 고르면 편집값에서 뺀다. 남겨 두면 저장값이 바뀐 뒤 고치지 않은 값이 변경으로 되살아난다
export const chooseLimit = (saved: Limits, draft: LimitChanges, name: LimitName, value: number): LimitChanges =>
  changedFields(saved, { ...draft, [name]: value });

// 이 앱은 중형 동성 조건만 고친다. 다른 조건이면 보여 주기만 한다
export const isSupported = (p: Pick<Preferences, 'taxi_type' | 'gender_rule'>) => p.taxi_type === 'MEDIUM' && p.gender_rule === 'SAME_GENDER';

export type Turn = { isCurrent: () => boolean; discard: () => void };
export type Seen<T> = { value: T; at: number; receivedAt: number };
export type Live<T> = { seen: Seen<T> | null; failure: Failed | null; busy: boolean };

// at은 조회를 시작한 때다. 답이 늦게 와도 남은 시간을 길게 보여 주지 않는다. receivedAt은 답을 받은 때로, 마감 뒤 조회가 이르지 않게 한다
export function createLive<T>(isActive: () => boolean, show: (change: Partial<Live<T>>) => void, isDroppedOnFailure = false) {
  const inOrder = createLatest();
  let fresh: Seen<T> | null = null;
  let loading = false;
  return {
    isActive,
    // 버튼이 다시 그려지기 전에 한 번 더 눌린 것을 가린다
    isLoading: () => loading,
    load(read: (turn: Turn) => Promise<T>): Promise<void> {
      if (!isActive()) return Promise.resolve();
      return inOrder(async (isLatest) => {
        const isCurrent = () => isLatest() && isActive();
        const at = Date.now();
        fresh = null;
        loading = true;
        show({ busy: true });
        try {
          const value = await read({ isCurrent, discard: () => void (isCurrent() && show({ seen: null })) });
          if (!isCurrent()) return;
          loading = false;
          fresh = { value, at, receivedAt: Date.now() };
          show({ seen: fresh, failure: null, busy: false });
        } catch (e) {
          if (!isCurrent()) return;
          loading = false;
          const failure = failureOf(e);
          show({ failure, busy: false, ...(isDroppedOnFailure || failure.isFinal ? { seen: null } : {}) });
        }
      });
    },
    // 쓰기는 이 값으로만 한다. 조회 중이거나 조회에 실패했거나 떠난 화면이면 null이다
    current: (): Seen<T> | null => (isActive() ? fresh : null),
    // 권한이 거절되면 다시 조회하기 전에 부른다. 떠난 화면이어도 버린다. 진행 중이던 조회는 뒤이은 load가 밀어낸다
    drop(): void {
      fresh = null;
      show({ seen: null, failure: null });
    },
  };
}
