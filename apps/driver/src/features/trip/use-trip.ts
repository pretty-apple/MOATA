import { ApiError, useStream, useTask } from '@moata/shared';
import { useIsFocused } from 'expo-router';
import { useEffect, useRef, useState } from 'react';

import { api } from '../auth/api';
import { useForeground } from '../navigation/voice';
import { readTrip } from './api';
import { createFirstLoad } from './first-load';
import { isBoarding, isDone, newer, nextParty, screenOf, waitsForVia, type Saving, type Trip } from './rules';

const POLL_MS = 15_000;
const DOUBLE_TAP_MS = 1000;

const stepOf = (trip: Trip | null) => trip && `${screenOf(trip)}/${nextParty(trip)?.callId}/${nextParty(trip)?.members[0].participant_id}`;

export function useTrip(tripId: string) {
  const [trip, setTrip] = useState<Trip | null>(null);
  const [loadError, setLoadError] = useState('');
  const saving = useTask();
  const savedAt = useRef(-Infinity);
  const [failedStep, setFailedStep] = useState<string | null>(null);
  const focused = useIsFocused();
  const foreground = useForeground();
  const active = focused && foreground;

  const show = (next: Trip) => setTrip((old) => newer(old, next));
  const read = async () => {
    const next = await readTrip(tripId);
    show(next);
    return next;
  };
  const refresh = () => void read().catch((e) => {
    if (!(e instanceof ApiError)) console.error(e);
  });
  const [first] = useState(() => createFirstLoad({ tripId, read: () => readTrip(tripId), show, fail: setLoadError, refresh }));

  useEffect(() => {
    if (active) first.resume();
  }, [active]);

  useStream('driver', api, (event) => first.onEvent(event, active, trip));

  const polls = active && trip !== null && (isBoarding(trip) || waitsForVia(trip));
  useEffect(() => {
    if (!polls) return;
    const timer = setInterval(refresh, POLL_MS);
    return () => clearInterval(timer);
  }, [polls]);

  const save = (what: Saving, send: () => Promise<unknown>) => {
    if (Math.abs(Date.now() - savedAt.current) < DOUBLE_TAP_MS) return;
    setFailedStep(stepOf(trip));
    void saving.run(async () => {
      try {
        await send();
      } catch (e) {
        const now = await read().catch(() => null);
        if (!now || !isDone(what, now)) throw e;
        savedAt.current = Date.now();
        return;
      }
      await read();
      savedAt.current = Date.now();
    });
  };

  return {
    trip, active, load: first.load, save, loadError, busy: saving.busy,
    error: failedStep === stepOf(trip) ? saving.error : '',
  };
}
