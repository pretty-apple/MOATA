import { ApiError } from '@moata/shared/src/api.ts';
import { messageOf } from '@moata/shared/src/synced.ts';

import { concerns, type Trip } from './rules.ts';

type Event = { type: string; data: any; scope?: string; state_version?: number | null };
type Links = { tripId: string; read: () => Promise<Trip>; show: (trip: Trip) => void; fail: (message: string) => void; refresh: () => void; need: (version: number) => boolean };

export function createFirstLoad({ tripId, read, show, fail, refresh, need }: Links) {
  let running = false;
  let again = false;
  let loaded: Trip | null = null;

  const mayConcern = ({ type, data }: Event) => type === 'auth.ok' || (data?.trip_id ? data.trip_id === tripId : Boolean(data?.call_id));

  async function load() {
    if (running) return;
    running = true;
    fail('');
    let next: Trip | null;
    let problem: unknown;
    do {
      again = false;
      next = null;
      try {
        next = await read();
      } catch (e) {
        if (!(e instanceof ApiError)) console.error(e);
        problem = e;
      }
    } while (again);
    running = false;
    if (!next) return fail(messageOf(problem));
    loaded = next;
    show(next);
  }

  function resume() {
    if (loaded) refresh();
    else if (running) again = true;
    else void load();
  }

  return {
    load,
    resume,
    reread(version: number) {
      if (need(version)) resume();
    },
    onEvent(event: Event, active: boolean, trip: Trip | null) {
      const { type, scope, state_version, data } = event;
      const isChange = (type === 'trip.destination_changed' || type === 'pickup.changed') && scope === 'SHIFT' && data?.trip_id === tripId;
      if (isChange && typeof state_version === 'number' && !need(state_version)) return;
      const known = trip ?? loaded;
      if (known) {
        if (active && concerns(event, known)) refresh();
      } else if (running) again ||= mayConcern(event);
      else if (active && event.type === 'auth.ok') void load();
    },
  };
}
