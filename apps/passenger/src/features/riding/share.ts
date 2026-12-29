import { ApiError, type Api } from '@moata/shared/src/api.ts';

import { isSameMe, type Me } from './ride.ts';

export type Shared = Me & { share_id: string; share_url: string; started_at: string; expires_at: string };
type Disk = { read(): Promise<Shared | null>; write(record: Shared | null): Promise<void> };
export type Shelf = ReturnType<typeof createShelf>;
type Links = { request: Api['request']; shelf: Shelf; getMe: () => Me | null; now: () => number };

function createLine() {
  let last: Promise<unknown> = Promise.resolve();
  return <T>(task: () => Promise<T>): Promise<T> => {
    const next = last.catch(() => {}).then(task);
    last = next;
    return next;
  };
}

export function createShelf({ read, write }: Disk) {
  const inLine = createLine();
  const watchers = new Set<(removed: Shared) => void>();
  return {
    ended: new Set<string>(),
    onRemove(watch: (removed: Shared) => void) {
      watchers.add(watch);
      return () => void watchers.delete(watch);
    },
    update: (change: (saved: Shared | null) => Shared | null) => inLine(async () => {
      const saved = await read();
      const next = change(saved);
      if (next !== saved) {
        const isWritten = await write(next).then(() => true, () => console.warn('공유 기록을 저장하지 못했어요'));
        if (isWritten && saved && !next) watchers.forEach((watch) => watch(saved));
      }
      return next;
    }),
  };
}

export function createShare({ request, shelf, getMe, now }: Links) {
  const listeners = new Set<() => void>();
  const none: { record: Shared | null } = { record: null };
  let state = none;
  const inLine = createLine();

  const set = (record: Shared | null) => {
    state = { record };
    listeners.forEach((notify) => notify());
  };
  const isOver = (record: Shared) => Date.parse(record.expires_at) <= now();
  const isUsable = (record: Shared | null) => !!record && isSameMe(record, getMe()) && !isOver(record);
  const isSameShare = (a: Shared | null, b: Shared) => isSameMe(a, b) && a?.share_id === b.share_id;

  return {
    get: () => (isUsable(state.record) ? state : none),
    subscribe(notify: () => void) {
      listeners.add(notify);
      const unwatch = shelf.onRemove((removed) => {
        if (isSameShare(state.record, removed)) set(null);
      });
      return () => {
        unwatch();
        listeners.delete(notify);
      };
    },
    load: () => inLine(async () => {
      if (!getMe()) return;
      const saved = await shelf.update((found) => (found && isSameMe(found, getMe()) && isOver(found) ? null : found));
      if (!getMe()) return;
      if (isUsable(saved)) set(saved);
      else if (state.record && !isUsable(state.record)) set(null);
    }),
    start: () => inLine(async () => {
      const me = getMe();
      if (!me) throw new ApiError(0, 'CHECKING', '운행 상태를 확인하고 있어요. 잠시 뒤 다시 눌러 주세요.');
      const { share_id, share_url, started_at, expires_at } = await request<Omit<Shared, keyof Me>>('POST', `/customer/calls/${encodeURIComponent(me.call_id)}/share-links`);
      const check = () => {
        if (!isSameMe(me, getMe())) throw new ApiError(0, 'CHANGED', '운행 상태가 바뀌었어요. 다시 확인해 주세요.');
        if (!shelf.ended.has(share_id)) return;
        if (state.record?.share_id === share_id) set(null);
        throw new ApiError(0, 'ENDED', '방금 공유를 종료했어요. 다시 눌러 주세요.');
      };
      check();
      const record = { ...me, share_id, share_url, started_at, expires_at };
      set(record);
      await shelf.update((saved) => (isSameMe(me, getMe()) && !shelf.ended.has(share_id) ? record : saved));
      check();
      return record;
    }),
    stop: () => inLine(async () => {
      const { record } = state;
      if (!record || !isUsable(record)) return;
      await request('DELETE', `/customer/share-links/${encodeURIComponent(record.share_id)}`).catch((e) => {
        if (!(e instanceof ApiError) || e.code !== 'SHARE_LINK_NOT_FOUND') throw e;
      });
      shelf.ended.add(record.share_id);
      if (state.record === record) set(null);
      await shelf.update((saved) => (isSameShare(saved, record) ? null : saved));
    }),
    forget: (ended: Me | null) => inLine(async () => {
      if (state.record) set(null);
      await shelf.update((saved) => (isSameMe(saved, ended) ? null : saved));
    }),
  };
}
