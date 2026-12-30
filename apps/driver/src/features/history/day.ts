/** 한국 날짜 "2026-12-28". 기기의 시간대와 상관없이 서버와 같은 날을 고른다. */
export const koreaToday = (now = new Date()) => new Date(now.getTime() + 9 * 3600_000).toISOString().slice(0, 10);

export function moveDay(day: string, by: number): string {
  const at = new Date(`${day}T00:00:00Z`);
  at.setUTCDate(at.getUTCDate() + by);
  return at.toISOString().slice(0, 10);
}

const WEEK = '일월화수목금토';
export function dayTitle(day: string): string {
  const at = new Date(`${day}T00:00:00Z`);
  return `${at.getUTCMonth() + 1}월 ${at.getUTCDate()}일 (${WEEK[at.getUTCDay()]})`;
}

export const minutesOf = (from: string | null, to: string | null) => (from && to ? Math.round((Date.parse(to) - Date.parse(from)) / 60_000) : null);
