import { ApiError, useStream, useTask } from '@moata/shared';
import { useIsFocused } from 'expo-router';
import { useEffect, useRef, useState } from 'react';

import { api } from '../auth/api';
import { useForeground } from '../navigation/voice';
import { readTrip } from './api';
import { concerns, isBoarding, isDone, newer, nextParty, screenOf, type Saving, type Trip } from './rules';

const POLL_MS = 15_000;
const DOUBLE_TAP_MS = 1000;

const stepOf = (trip: Trip | null) => trip && `${screenOf(trip)}/${nextParty(trip)?.callId}/${nextParty(trip)?.members[0].participant_id}`;

export function useTrip(tripId: string) {
  const [trip, setTrip] = useState<Trip | null>(null);
  const reading = useTask();
  const saving = useTask();
  const savedAt = useRef(-Infinity);
  const [failedStep, setFailedStep] = useState<string | null>(null);
  const focused = useIsFocused();
  const foreground = useForeground();
  const active = focused && foreground;

  const read = async () => {
    const next = await readTrip(tripId);
    setTrip((old) => newer(old, next));
    return next;
  };
  const refresh = () => void read().catch((e) => {
    if (!(e instanceof ApiError)) console.error(e);
  });
  const load = () => reading.run(read);

  useEffect(() => {
    if (active) void (trip ? refresh() : load());
  }, [active]);

  useStream('driver', api, (event) => {
    if (!active) return;
    if (!trip) {
      if (event.type === 'auth.ok') void load();
    } else if (concerns(event, trip)) refresh();
  });

  const polls = active && trip !== null && isBoarding(trip);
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
    trip, active, load, save, loadError: reading.error, busy: saving.busy,
    error: failedStep === stepOf(trip) ? saving.error : '',
  };
}
