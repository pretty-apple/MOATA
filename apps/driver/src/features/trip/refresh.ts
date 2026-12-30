import { ApiError } from '@moata/shared/src/api.ts';

import { isOver, newer, type Trip } from './rules.ts';

const RETRY_MS = 5000;

type Links = { read: () => Promise<Trip>; show: (trip: Trip) => void; wait: (version: number) => void };

export function createRefresh({ read, show, wait }: Links) {
  let active = false;
  let running = false;
  let again = false;
  let needed = 0;
  let latest: Trip | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let line: Promise<unknown> = Promise.resolve();

  const isSettled = () => latest !== null && (isOver(latest) || latest.state_version >= needed);

  function retry() {
    clearTimeout(timer);
    if (active && !(latest && isOver(latest))) timer = setTimeout(run, RETRY_MS);
  }

  function keep(next: Trip) {
    latest = newer(latest, next);
    show(next);
    if (isSettled()) clearTimeout(timer);
    else if (!running) retry();
  }

  function load(): Promise<Trip> {
    const next = line.then(read).then((trip) => {
      keep(trip);
      return trip;
    });
    line = next.catch(() => {});
    return next;
  }

  async function run() {
    if (!active) return;
    again = true;
    if (running) return;
    running = true;
    clearTimeout(timer);
    let done = false;
    while (again && active) {
      again = false;
      done = await load().then(isSettled, (e) => {
        if (!(e instanceof ApiError)) console.error(e);
        return false;
      });
    }
    running = false;
    if (!done) retry();
  }

  return {
    keep,
    load,
    run: () => void run(),
    need(version: number) {
      if (latest && version <= latest.state_version) return false;
      needed = Math.max(needed, version);
      wait(needed);
      return true;
    },
    resume: () => void (active = true),
    pause() {
      active = false;
      clearTimeout(timer);
    },
  };
}
