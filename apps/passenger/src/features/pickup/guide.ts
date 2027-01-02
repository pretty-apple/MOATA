import { ApiError, type Api } from '@moata/shared/src/api.ts';
import { createSynced } from '@moata/shared/src/synced.ts';

import type { LatLng } from '../riding/map-props.ts';
import type { Assigned } from './assignment.ts';

export type Guide = {
  pickup: { pickup_zone_id: string; name: string; bay_id: string; bay_name: string } & LatLng;
  sign_text: string | null;
  walk_seconds: number | null;
  walk_polyline: string | null;
  vehicle: { plate_number: string; model: string | null; taxi_type: 'MEDIUM' | 'LARGE' | 'DELUXE'; color: string | null };
  driver?: { name: string; photo_url: string | null };
  vehicle_location: { is_delayed: boolean } | null;
  crossing?: unknown;
  is_path_blocked: boolean;
};
type GuideState = { guide: Guide | null; isHeld: boolean; error: string };
type Links = { request: Api['request']; assignment: Assigned; onDoubt: () => void; locate: () => Promise<LatLng | null> };

/** 안내에는 운행 ID가 없어 구역·칸·차량 번호로 같은 배정인지 본다. */
export const isGuideOf = (guide: Pick<Guide, 'pickup' | 'vehicle'>, { pickup, vehicle }: Assigned) =>
  guide.vehicle.plate_number === vehicle.plate_number && (!pickup || (guide.pickup.pickup_zone_id === pickup.pickup_zone_id && guide.pickup.bay_id === pickup.bay_id));

/** 배정과 안내를 따로 조회하므로, 둘 중 하나라도 막혔다고 하면 이동 안내를 멈춘다. */
export const isMoveBlocked = (assignment: Assigned, guide: Guide | null) => assignment.is_pickup_blocked || !!guide?.is_path_blocked;

/** 배정 하나의 승차 안내. 안내가 배정과 다르면 보류(isHeld)하고 배정부터 다시 확인하게 한다. */
export function createGuide({ request, assignment, onDoubt, locate }: Links) {
  let reading = 0;
  async function read(isCurrent: () => boolean): Promise<Guide> {
    reading++;
    return ask(isCurrent).finally(() => reading--);
  }
  async function ask(isCurrent: () => boolean): Promise<Guide> {
    const here = await locate().catch(() => null); // 위치를 몰라도 승차 지점과 차량은 안내한다
    try {
      const guide = await request<Guide>('GET', `/customer/calls/${encodeURIComponent(assignment.call_id)}/pickup-guide${here ? `?lat=${here.lat}&lng=${here.lng}` : ''}`);
      if (!isGuideOf(guide, assignment)) throw new ApiError(409, 'ASSIGNMENT_CHANGED', '배정이 바뀌고 있어요. 잠시 후 다시 확인할게요.');
      const old = store.get().guide;
      if (old?.driver?.photo_url && guide.driver?.photo_url && old.driver.name === guide.driver.name && old.vehicle.plate_number === guide.vehicle.plate_number)
        return { ...guide, driver: old.driver };
      return guide;
    } catch (e) {
      if (e instanceof ApiError && [403, 404, 409].includes(e.status) && isCurrent()) {
        store.set({ guide: null, isHeld: true });
        onDoubt();
      }
      if (e instanceof ApiError && e.status === 409 && e.code !== 'ASSIGNMENT_CHANGED') throw new ApiError(e.status, e.code, '지금은 승차 안내를 볼 수 없어요. 배차가 아직 확정되지 않았거나, 취소됐거나, 운행이 끝났을 수 있어요.');
      throw e;
    }
  }
  const store = createSynced({ guide: null, isHeld: false, error: '' } as GuideState, read, (guide) => store.set({ guide, isHeld: false }));
  return { ...store, refresh: () => (reading ? store.settled() : store.refresh()) };
}
