import type { Route } from './guide.ts';
import { isLost, MAX_AGE_MS, QUIET_MS, type TripAction, type TripState } from './trip.ts';

const RETRY_MS = 5000;

type Links<R extends Route> = { request: (state: TripState<R>) => Promise<R>; dispatch: (action: TripAction<R>) => void };

export function createRerouter<R extends Route>({ request, dispatch }: Links<R>) {
  let state: TripState<R> | null = null;
  let busy = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let search = 0;
  let retryAt = 0;
  let received = 0;

  function check() {
    clearTimeout(timer);
    if (!state) return;
    const now = Date.now();
    if (!state.searching) {
      if (!isLost(state)) return;
      const quiet = state.reroutedAt + QUIET_MS - now;
      if (quiet > 0) timer = setTimeout(check, quiet);
      else dispatch({ type: 'search', now });
      return;
    }
    if (state.searches !== search) {
      search = state.searches;
      retryAt = 0;
    }
    if (busy || received === search || !state.position) return;
    retryAt = Math.min(retryAt, now + RETRY_MS);
    if (retryAt > now) {
      timer = setTimeout(check, retryAt - now);
      return;
    }
    if (state.gps && now - state.position.time > MAX_AGE_MS) return;
    void send(state, search);
  }

  async function send(from: TripState<R>, id: number) {
    busy = true;
    try {
      const route = await request(from);
      if (state && id === search) {
        received = id;
        dispatch({ type: 'reroute', route, id, now: Date.now() });
      }
    } catch {
      if (id === search) retryAt = Date.now() + RETRY_MS;
    } finally {
      busy = false;
      check();
    }
  }

  return {
    update(next: TripState<R>) {
      state = next;
      check();
    },
    stop() {
      state = null;
      clearTimeout(timer);
    },
  };
}
