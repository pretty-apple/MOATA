export type Clock = ReturnType<typeof createClock>;

/**
 * 서버 시각. 기기 시계를 바꿔도 흔들리지 않는다.
 * 서버는 초 아래를 버리고 보내므로 정확한 값 대신 범위를 안다. `now`는 가장 늦은 쪽이라 마감을 넘겨 응답을 열어 두지 않고,
 * `past`는 가장 이른 쪽이라 위치를 미래 시각으로 적지 않는다.
 */
export function createClock(tick: () => number = () => performance.now()) {
  let latest: number | null = null;
  let earliest: number | null = null;
  return {
    now: () => (latest === null ? null : tick() + latest),
    past: () => (earliest === null ? null : tick() + earliest),
    sync(serverTime: string, sentAt: number) {
      const at = Date.parse(serverTime);
      if (Number.isNaN(at)) return;
      latest = Math.min(latest ?? Infinity, at + 1000 - sentAt);
      earliest = Math.max(earliest ?? -Infinity, at - tick());
    },
    reset: () => void (latest = earliest = null),
    tick,
  };
}
