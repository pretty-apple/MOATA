import { ApiError } from './api.ts';

/** 서버가 저장했는지 알 수 없는 실패. */
export const isUnsure = (e: unknown) => e instanceof ApiError && (e.status < 400 || e.status >= 500);

type Links<T> = { send: () => Promise<T>; isOpen: () => Promise<boolean>; wait: () => Promise<void>; onUnsure?: () => void };

/** 결과를 모르면 먼저 조회하고, 아직 응답 전일 때만 같은 요청을 다시 보낸다. 조회에서 이미 끝났으면 null이다. */
export async function respond<T>({ send, isOpen, wait, onUnsure }: Links<T>): Promise<T | null> {
  const retryUnsure = (e: unknown) => {
    if (!isUnsure(e)) throw e;
    return undefined;
  };
  for (;;) {
    const sent = await send().then((value) => ({ value }), retryUnsure);
    if (sent) return sent.value;
    onUnsure?.();
    let open: boolean | undefined;
    while (open === undefined) {
      await wait();
      open = await isOpen().catch(retryUnsure);
    }
    if (!open) return null;
  }
}
