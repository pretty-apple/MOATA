import { restartStream, useLive, useStream } from '@moata/shared';
import { createContext, useContext, useEffect, useMemo, useSyncExternalStore, type ReactNode } from 'react';

import { api } from '../auth/api';
import { isSumo, useSumoFeed } from '../location/sumo';
import { useLocationReport } from '../location/report';
import { createDuty, watchOf, type Duty } from './duty';

const Context = createContext<Duty | null>(null);

/** 로그인할 때마다 새로 만들어, 로그아웃하거나 계정이 바뀌면 근무·타이머·위치 감시가 함께 사라진다. */
export function DutyProvider({ session, isLoggedIn, children }: { session: number; isLoggedIn: boolean; children: ReactNode }) {
  const duty = useMemo(() => createDuty(api.inSession(session)), [session]);
  return (
    <Context.Provider value={duty}>
      {isLoggedIn ? <Watch key={session} duty={duty} /> : null}
      {children}
    </Context.Provider>
  );
}

export function useDuty() {
  const duty = useContext(Context)!;
  return { duty, state: useSyncExternalStore(duty.subscribe, duty.get, duty.get) };
}

function Watch({ duty }: { duty: Duty }) {
  const { state } = useDuty();
  useSumoFeed();
  useLive(duty, api.clock, watchOf(state));
  const send = useStream('driver', api, duty.onEvent);
  const shiftId = state.me?.shift?.shift_id;
  useEffect(() => {
    if (shiftId) restartStream('driver', api);
  }, [shiftId]);
  const problem = useLocationReport({ duty, shiftId: isSumo ? undefined : shiftId, send, now: api.clock.past });

  useEffect(() => duty.set({ locationProblem: problem }), [duty, problem]);
  return null;
}
