import { useEffect, useSyncExternalStore } from 'react';

import { api } from '../auth/api';
import type { Position } from '../navigation/guide';

export const isSumo = process.env.EXPO_PUBLIC_SUMO === '1';
type Taxi = {
  lat: number; lng: number; heading: number; meters: number; eta: number; time: number; leg: number;
  stopped: boolean; ready: boolean; guided: boolean; error: string | null; traffic: string | null;
};
let taxi: Taxi | null = null;
const watchers = new Set<() => void>();
function subscribe(fn: () => void) {
  watchers.add(fn);
  return () => { watchers.delete(fn); };
}
const read = () => taxi;
export const useTaxi = () => useSyncExternalStore(subscribe, read, read);
const getTaxi = () => api.request<Taxi>('GET', '/driver/sumo');

// 로그인 세션마다 한 번만 구독한다. 차량 좌표는 서버에서 근무 세션으로 직접 보고한다.
export function useSumoFeed() {
  useEffect(() => {
    if (!isSumo) return;
    let off = false;
    let timer: ReturnType<typeof setTimeout>;
    async function tick() {
      const next = await getTaxi().catch(() => null);
      if (off) return;
      taxi = next;
      watchers.forEach((fn) => fn());
      timer = setTimeout(tick, 650);
    }
    void tick();
    return () => { off = true; clearTimeout(timer); taxi = null; };
  }, []);
}

export function watchSumo(move: (position: Position) => void, problem: (msg: string) => void) {
  const update = () => {
    if (!taxi || taxi.error) return problem('잠실 SUMO 연결을 확인해 주세요.');
    const { lat, lng, heading } = taxi;
    problem('');
    move({ lat, lng, heading, time: Date.now(), accuracy: 3 });
  };
  update();
  return subscribe(update);
}

export async function sumoStart() {
  const at = Date.now();
  const { lat, lng } = await getTaxi();
  return { place: { lat, lng, accuracy_meters: 3 }, isFresh: () => Date.now() - at < 10000 };
}
