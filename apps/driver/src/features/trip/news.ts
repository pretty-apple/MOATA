import type { Trip } from './rules.ts';

const SHOW_MS = 10_000;
export const CHECKING = '바뀐 목적지를 확인하고 있어요';

export type News = { text: string };

export function createNews(told: number, show: (news: News | null) => void) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  return {
    update(moved: Trip['moved']) {
      if (!moved || moved.count === told) return false;
      told = moved.count;
      show({ text: `목적지가 바뀌었어요. ${moved.name} 방향으로 안내할게요` });
      clearTimeout(timer);
      timer = setTimeout(() => show(null), SHOW_MS);
      return true;
    },
    stop: () => clearTimeout(timer),
  };
}

export const noticeOf = (outdated: boolean, news: News | null, routeProblem: string) => (outdated ? CHECKING : news?.text ?? routeProblem);
