export const won = (amount: number | null | undefined) => (amount === null || amount === undefined ? '요금 확인 중' : `${amount.toLocaleString('ko-KR')}원`);

export const distance = (meters: number) => (meters < 1000 ? `${meters}m` : `${(meters / 1000).toFixed(1)}km`);

export const minutes = (seconds: number) => Math.ceil(seconds / 60);

export function minuteRange(fromSeconds: number, toSeconds: number): string {
  const [from, to] = [minutes(fromSeconds), minutes(toSeconds)];
  return from === to ? `${from}분` : `${from}~${to}분`;
}

/** 서버의 UTC 시각을 한국 시각 "22:05"로. */
export const koreanTime = (iso: string) => new Date(Date.parse(iso) + 9 * 3600_000).toISOString().slice(11, 16);
