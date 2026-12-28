import { ApiError } from './api.ts';

const OVERLAP_MS = 4000;

export const messageOf = (e: unknown) => (e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.');

/**
 * 여러 번 겹쳐 조회해도 뒤에 시작한 조회가 이기는 상태. 버려진 조회는 상태에도, 부른 쪽의 판단에도 쓰지 않는다.
 * `read`는 도중에 상태를 바꾸기 전에 `isCurrent`로 아직 유효한지 확인한다.
 */
export function createSynced<State extends { error: string }, Data>(initial: State, read: (isCurrent: () => boolean) => Promise<Data>, apply: (data: Data) => void) {
  const listeners = new Set<() => void>();
  let state = initial;
  let isOpen = false;
  let started = 0;
  let oldest = 0; // 이보다 먼저 시작한 조회는 버린다
  let running = 0;
  let startedAt = 0;
  let last: Promise<void> = Promise.resolve();

  const set = (patch: Partial<State>) => {
    if (!isOpen) return;
    state = { ...state, ...patch };
    listeners.forEach((notify) => notify());
  };

  async function run(isFresh: boolean): Promise<Data> {
    const mine = ++started;
    if (isFresh) oldest = mine;
    const isCurrent = () => isOpen && mine >= oldest;
    running++;
    startedAt = performance.now();
    try {
      const data = await read(isCurrent);
      if (!isCurrent()) throw new ApiError(0, 'SUPERSEDED', '상태를 다시 확인하고 있어요.');
      oldest = mine;
      apply(data);
      set({ error: '' } as Partial<State>);
      return data;
    } catch (e) {
      if (isCurrent()) set({ error: messageOf(e) } as Partial<State>);
      throw e;
    } finally {
      running--;
    }
  }
  const follow = (isFresh: boolean) => (last = isOpen ? run(isFresh).then(() => {}, () => {}) : Promise.resolve());

  return {
    set,
    /** 지금부터 새로 조회한다. 먼저 시작한 조회는 모두 버린다. */
    sync: () => run(true),
    load: () => follow(true),
    /** 놓친 것이 없는지 보는 보조 조회. 진행 중인 조회가 있으면 겹치지 않는다. */
    refresh: () => (running && performance.now() - startedAt < OVERLAP_MS ? last : follow(false)),
    async settled() {
      for (let seen; seen !== last; ) await (seen = last);
    },
    get: () => state,
    isOpen: () => isOpen,
    open: () => void (isOpen = true),
    close: () => void (isOpen = false),
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
  };
}

/** 같은 명령에는 같은 키를 준다. */
export function createKeys(newKey: () => string) {
  const keys = new Map<string, string>();
  return (path: string, body: unknown) => {
    const command = `${path} ${JSON.stringify(body)}`;
    if (!keys.has(command)) keys.set(command, newKey());
    return keys.get(command)!;
  };
}
