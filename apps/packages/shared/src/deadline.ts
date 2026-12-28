import type { Clock } from './clock.ts';

const RECHECK_MS = 1000;
const LATE_CHECKS = 5;
const MAX_TIMER_MS = 2 ** 31 - 1;

export type Watch = { every: number | null; deadline: string | null };

/**
 * 알림을 놓쳐도 상태가 맞도록 정한 간격과 마감에 맞춰 조회한다.
 * 앱의 시계가 서버보다 조금 이르므로 마감 뒤에는 몇 번 더 자주 확인한다.
 */
export function keepFresh({ clock, every, deadline, load }: Watch & { clock: Clock; load: () => void }) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let checks = 0;
  const plan = () => {
    let wait = every ?? Infinity;
    if (deadline && checks < LATE_CHECKS) {
      const now = clock.now();
      const left = now === null ? 0 : Date.parse(deadline) - now;
      if (left <= 0) checks++;
      wait = Math.min(wait, left > 0 ? left : RECHECK_MS);
    }
    if (wait === Infinity) return;
    timer = setTimeout(() => {
      load();
      plan();
    }, Math.min(wait, MAX_TIMER_MS));
  };
  plan();
  return () => clearTimeout(timer);
}
