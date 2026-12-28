import { useEffect, useState } from 'react';
import { AppState } from 'react-native';

import type { Clock } from './clock';
import { keepFresh, type Watch } from './deadline';

const TICK_MS = 250;

type Store = { open: () => void; close: () => void; load: () => Promise<void>; refresh: () => Promise<void> };

/** 화면이 떠 있는 동안 상태를 맞춘다. 처음 열 때와 앱으로 돌아올 때 조회하고, 그 사이에는 `every`와 `deadline`에 맞춰 확인한다. */
export function useLive(store: Store, clock: Clock, { every, deadline }: Watch) {
  useEffect(() => {
    store.open();
    void store.load();
    const back = AppState.addEventListener('change', (state) => {
      if (state !== 'active') return;
      clock.reset();
      void store.load();
    });
    return () => {
      back.remove();
      store.close();
    };
  }, [store, clock]);

  useEffect(
    () => keepFresh({ clock, every, deadline, load: () => void (AppState.currentState !== 'background' && store.refresh()) }),
    [store, clock, every, deadline],
  );
}

/** 마감까지 남은 초. 서버 시각을 모르면 null이다. */
export function useSecondsLeft(clock: Clock, deadline: string | null | undefined): number | null {
  const read = () => {
    const now = clock.now();
    return !deadline || now === null ? null : Math.max(0, Math.ceil((Date.parse(deadline) - now) / 1000));
  };
  const [, setSeconds] = useState(read);
  useEffect(() => {
    if (!deadline) return;
    const timer = setInterval(() => setSeconds(read()), TICK_MS);
    return () => clearInterval(timer);
  }, [clock, deadline]);
  return read();
}
