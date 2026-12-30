import { useStream, useTask } from '@moata/shared';
import { useIsFocused } from 'expo-router';
import { useEffect, useMemo, useRef, useState } from 'react';

import { api } from '../auth/api';
import { useForeground } from '../navigation/voice';
import { readTrip } from './api';
import { createFirstLoad } from './first-load';
import { createRefresh } from './refresh';
import { follow, isBoarding, isDone, isOutdated, nextParty, screenOf, waitsForVia, type Saving, type Trip } from './rules';

const POLL_MS = 15_000;
const DOUBLE_TAP_MS = 1000;

const stepOf = (trip: Trip | null) => trip && `${screenOf(trip)}/${nextParty(trip)?.callId}/${nextParty(trip)?.members[0].participant_id}`;

export function useTrip(tripId: string) {
  const [trip, setTrip] = useState<Trip | null>(null);
  const [needed, setNeeded] = useState(0);
  const [loadError, setLoadError] = useState('');
  const saving = useTask();
  const savedAt = useRef(-Infinity);
  const [failedStep, setFailedStep] = useState<string | null>(null);
  const focused = useIsFocused();
  const foreground = useForeground();
  const active = focused && foreground;

  const [refresh] = useState(() => createRefresh({ read: () => readTrip(tripId), show: (next) => setTrip((old) => follow(old, next)), wait: setNeeded }));
  const [first] = useState(() => createFirstLoad({ tripId, read: () => readTrip(tripId), show: refresh.keep, fail: setLoadError, refresh: refresh.run, need: refresh.need }));

  useEffect(() => {
    if (!active) return;
    refresh.resume();
    first.resume();
    return refresh.pause;
  }, [active]);

  useStream('driver', api, (event) => first.onEvent(event, active, trip));

  const polls = active && trip !== null && (isBoarding(trip) || waitsForVia(trip));
  useEffect(() => {
    if (!polls) return;
    const timer = setInterval(refresh.run, POLL_MS);
    return () => clearInterval(timer);
  }, [polls]);

  const save = (what: Saving, send: () => Promise<unknown>) => {
    if (Math.abs(Date.now() - savedAt.current) < DOUBLE_TAP_MS) return;
    setFailedStep(stepOf(trip));
    void saving.run(async () => {
      try {
        await send();
      } catch (e) {
        const now = await refresh.load().catch(() => null);
        if (!now || !isDone(what, now)) throw e;
        savedAt.current = Date.now();
        return;
      }
      await refresh.load();
      savedAt.current = Date.now();
    });
  };

  const shown = useMemo(() => (trip && isOutdated(trip, needed) ? { ...trip, outdated: true } : trip), [trip, needed]);
  return {
    trip: shown, active, load: first.load, reread: first.reread, save, loadError, busy: saving.busy,
    error: failedStep === stepOf(trip) ? saving.error : '',
  };
}
