import { ApiError, type Api } from '@moata/shared/src/api.ts';

import { isSameMe, type Me } from './ride.ts';

export type Shared = Me & { share_id: string; share_url: string; started_at: string; expires_at: string };
export type Shelf = { read(): Promise<Shared | null>; write(record: Shared | null): Promise<void> };
type Links = { request: Api['request']; shelf: Shelf; getMe: () => Me | null; now: () => number };

export function createShare({ request, shelf, getMe, now }: Links) {
  const listeners = new Set<() => void>();
  let state: { record: Shared | null } = { record: null };
  let last: Promise<unknown> = Promise.resolve();

  const set = (record: Shared | null) => {
    state = { record };
    listeners.forEach((notify) => notify());
  };
  const inLine = <T>(task: () => Promise<T>): Promise<T> => {
    const next = last.catch(() => {}).then(task);
    last = next;
    return next;
  };
  const isOver = (record: Shared) => Date.parse(record.expires_at) <= now();
  const isUsable = (record: Shared | null) => !!record && isSameMe(record, getMe()) && !isOver(record);
  const save = (record: Shared | null) => shelf.write(record).catch(() => console.warn('공유 기록을 저장하지 못했어요'));

  return {
    get: () => {
      if (state.record && !isUsable(state.record)) state = { record: null };
      return state;
    },
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
    load: () => inLine(async () => {
      if (!getMe()) return;
      const saved = await shelf.read();
      if (saved && isOver(saved)) await save(null);
      if (!getMe()) return;
      if (isUsable(saved)) set(saved);
      else if (state.record && !isUsable(state.record)) set(null);
    }),
    start: () => inLine(async () => {
      const me = getMe();
      if (!me) throw new ApiError(0, 'CHECKING', '운행 상태를 확인하고 있어요. 잠시 뒤 다시 눌러 주세요.');
      const { share_id, share_url, started_at, expires_at } = await request<Omit<Shared, keyof Me>>('POST', `/customer/calls/${encodeURIComponent(me.call_id)}/share-links`);
      if (!isSameMe(me, getMe())) throw new ApiError(0, 'CHANGED', '운행 상태가 바뀌었어요. 다시 확인해 주세요.');
      const record = { ...me, share_id, share_url, started_at, expires_at };
      set(record);
      await save(record);
      return record;
    }),
    stop: () => inLine(async () => {
      const { record } = state;
      if (!record) return;
      await request('DELETE', `/customer/share-links/${encodeURIComponent(record.share_id)}`).catch((e) => {
        if (!(e instanceof ApiError) || e.code !== 'SHARE_LINK_NOT_FOUND') throw e;
      });
      if (!isSameMe(record, getMe())) return;
      set(null);
      await save(null);
    }),
    forget: (ended: Omit<Me, 'participant_id'> & Partial<Me>) => inLine(async () => {
      if (state.record) set(null);
      const saved = await shelf.read();
      if (saved && isSameMe(saved, { ...saved, ...ended })) await save(null);
    }),
  };
}
