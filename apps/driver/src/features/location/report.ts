import * as SecureStore from 'expo-secure-store';
import { useEffect, useMemo, useState } from 'react';
import { Platform } from 'react-native';

import { useGps } from '../navigation/gps';
import type { Duty } from '../shift/duty';
import { locationProblem } from './permission';
import { createReporter, createSaved } from './reporter';
import { watchInBackground } from './task';

const CHECK_MS = 5000;
const KEY = 'moata-location-seq';
const SILENT = '서버와 연결이 고르지 않아요. 연결되면 바로 다시 보낼게요.';

const saved = createSaved({
  get: () => (Platform.OS === 'web' ? sessionStorage.getItem(KEY) : SecureStore.getItem(KEY)),
  set: (value) => (Platform.OS === 'web' ? sessionStorage.setItem(KEY, value) : SecureStore.setItem(KEY, value)),
});

type Links = { duty: Duty; shiftId: string | undefined; send: (message: object) => boolean; now: () => number | null };

/** 영업 중에만 위치를 재고 보낸다. 권한이나 위치 기능이 바뀌면 다시 확인한다. */
export function useLocationReport({ duty, shiftId, send, now }: Links): string {
  const reporter = useMemo(() => {
    // 위치 감시는 근무 상태가 바뀌어도 다시 시작하지 않으므로, 상태는 잴 때마다 읽는다
    const current = () => ({ shiftId: duty.get().me?.shift?.shift_id, duty: duty.get().current?.duty_status ?? ('OFFLINE' as const) });
    return createReporter({ send, now, phoneNow: Date.now, current, saved });
  }, [duty, send, now]);
  useEffect(() => reporter.begin(shiftId), [reporter, shiftId]);
  const { problem, retry } = useGps(!!shiftId, reporter.push, false, watchInBackground);
  const [isSilent, setSilent] = useState(false);

  useEffect(() => {
    if (!shiftId) return;
    const timer = setInterval(async () => {
      setSilent(reporter.isSilent());
      const found = await locationProblem(false).catch(() => problem);
      if (!found !== !problem) retry();
    }, CHECK_MS);
    return () => clearInterval(timer);
  }, [reporter, shiftId, problem]);
  return shiftId ? problem || (isSilent ? SILENT : '') : '';
}
