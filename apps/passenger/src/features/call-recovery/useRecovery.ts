import { useStream } from '@moata/shared';
import { keepFresh } from '@moata/shared/src/deadline.ts';
import { useFocusEffect } from 'expo-router';
import { useCallback, useMemo, useRef, useSyncExternalStore } from 'react';
import { AppState } from 'react-native';

import { api, useSession } from '../auth/api';
import { createRecovery } from './recovery';
import { watchOf } from './screen';

/** 화면을 보고 있는 동안 호출 하나를 서버와 맞춘다. callId가 null이면 진행 중인 호출을 서버에서 찾는다. */
export function useRecovery(callId: string | null) {
  const { session } = useSession();
  const recovery = useMemo(() => {
    const created = createRecovery({ request: api.inSession(session) });
    created.setSession(String(session));
    return created;
  }, [session]);
  const state = useSyncExternalStore(recovery.subscribe, recovery.getState, recovery.getState);
  const isFocused = useRef(false);

  useFocusEffect(
    useCallback(() => {
      const read = () => void (callId === null ? recovery.restore() : recovery.open(callId));
      isFocused.current = true;
      read();
      const back = AppState.addEventListener('change', (next) => {
        if (next !== 'active') return;
        api.clock.reset(); // 잠든 동안에는 기기의 경과 시간이 멈출 수 있다
        read();
      });
      return () => {
        isFocused.current = false;
        back.remove();
      };
    }, [recovery, callId]),
  );

  const { every, deadline } = watchOf(state);
  useFocusEffect(
    useCallback(() => {
      // 진행 중인 조회가 있으면 합쳐서, 느린 연결에서 앞의 조회를 계속 버리지 않게 한다
      const load = () => void (AppState.currentState !== 'background' && (callId === null ? recovery.restore() : recovery.open(callId)));
      return keepFresh({ clock: api.clock, every, deadline, load });
    }, [recovery, callId, every, deadline]),
  );

  useStream('customer', api, ({ type, scope, scope_id }) => {
    if (isFocused.current && (type === 'auth.ok' || (callId === null ? scope === 'CALL' : scope_id === callId))) void recovery.refresh();
  });

  return { ...state, reload: () => void recovery.refresh() };
}
