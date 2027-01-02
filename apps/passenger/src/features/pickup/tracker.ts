import { headingOf, wrap } from './find.ts';

type Permission = { granted: boolean; canAskAgain: boolean };
type Found = { coords: { latitude: number; longitude: number; accuracy: number | null }; timestamp: number };
type Watching = { remove: () => void };
type Phone = {
  getPermission: () => Promise<Permission>;
  askPermission: () => Promise<Permission>;
  watchPosition: (listen: (found: Found) => void, canPrompt: boolean) => Promise<Watching>;
  watchHeading: (listen: (found: { trueHeading: number; accuracy: number }) => void) => Promise<Watching>;
};
type Tracked = { found: Found | null; heading: number | null; isDenied: boolean };

const TURN_DEGREES = 5;
const RETRY_MS = 5000;

export function createTracker({ getPermission, askPermission, watchPosition, watchHeading }: Phone) {
  const listeners = new Set<() => void>();
  let state: Tracked = { found: null, heading: null, isDenied: false };
  let watching: Watching[] = [];
  let turn = 0;
  let isOpen = false;
  let hasAsked = false;
  let canPrompt = true;
  const set = (patch: Partial<Tracked>) => {
    state = { ...state, ...patch };
    listeners.forEach((notify) => notify());
  };

  async function start(mine: number) {
    const isCurrent = () => mine === turn;
    const keep = (started: Watching) => (isCurrent() ? void watching.push(started) : started.remove());
    let permission = await getPermission();
    if (!isCurrent()) return;
    if (!permission.granted && permission.canAskAgain && !hasAsked) {
      hasAsked = true;
      permission = await askPermission();
      if (!isCurrent()) return;
    }
    set({ isDenied: !permission.granted });
    if (!permission.granted) return;
    const watchPlace = async () => {
      while (isCurrent()) {
        try {
          return keep(await watchPosition((found) => isCurrent() && set({ found }), canPrompt));
        } catch {
          canPrompt = false;
          await new Promise((resolve) => setTimeout(resolve, RETRY_MS));
        }
      }
    };
    const heading = watchHeading((found) => {
      const next = headingOf(found);
      const { heading: shown } = state;
      const isSame = next === null || shown === null ? next === shown : Math.abs(wrap(next - shown)) <= TURN_DEGREES;
      if (isCurrent() && !isSame) set({ heading: next });
    }).then(keep);
    await Promise.allSettled([watchPlace(), heading]);
  }

  return {
    get: () => state,
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
    open() {
      if (isOpen) return;
      isOpen = true;
      start(++turn).catch(() => {});
    },
    close() {
      isOpen = false;
      turn++;
      watching.forEach((one) => one.remove());
      watching = [];
      if (state.heading !== null) set({ heading: null });
    },
  };
}
