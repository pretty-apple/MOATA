import type { LatLng } from '../riding/map-props.ts';
import type { FoundPlace } from './api.ts';
import type { Place } from './handoff.ts';

export type PinState = { place: Place | null; isBusy: boolean; notice: string; error: string };

export function createPin(start: Place | null, look: (at: LatLng) => Promise<FoundPlace[]>, messageOf: (e: unknown) => string) {
  let state: PinState = { place: start, isBusy: false, notice: '', error: '' };
  let last: LatLng | null = start;
  let turn = 0;
  const listeners = new Set<() => void>();
  const set = (next: Partial<PinState>) => {
    state = { place: null, isBusy: false, notice: '', error: '', ...next };
    listeners.forEach((one) => one());
  };
  const move = async (at: LatLng) => {
    const mine = ++turn;
    last = at;
    set({ isBusy: true });
    try {
      const [found] = await look(at);
      if (mine !== turn) return;
      if (!found) return set({ notice: '이 자리의 주소를 찾지 못했어요. 지도를 조금 움직여 주세요.' });
      const { is_in_service_area, name, address, lat, lng } = found;
      set(is_in_service_area ? { place: { name, address, lat, lng } } : { notice: '아직 모아타를 부를 수 없는 지역이에요.' });
    } catch (e) {
      if (mine === turn) set({ error: messageOf(e) });
    }
  };
  return {
    get: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => void listeners.delete(listener);
    },
    lift() {
      turn++;
      set({ isBusy: true });
    },
    move: (at: LatLng) => void move(at),
    choose(place: Place) {
      turn++;
      last = place;
      set({ place });
    },
    retry: () => void (last && move(last)),
  };
}
