export type CongestionLevel = 'LOW' | 'MEDIUM' | 'HIGH';
type Forecast = { wait_seconds: number | null; remaining_capacity: number | null };
export type Zone = {
  pickup_zone_id: string;
  name: string;
  is_closed: boolean;
  waiting_passenger_count: number | null;
  entering_vehicle_count: number | null;
  free_bay_count: number | null;
  congestion_level: CongestionLevel | null;
  wait_seconds: number | null;
  forecast_5m: Forecast | null;
  forecast_10m: Forecast | null;
};
export type ZoneEstimate = { pickup_zone_id: string; walk_seconds: number };
export type ZoneTime = 'now' | 'in5' | 'in10';

/** 그 시점에 걷는 시간과 기다리는 시간(초). 모르면 null이다. 0초는 아는 값이다. */
export function zoneSeconds(zone: Zone, estimates: ZoneEstimate[], time: ZoneTime) {
  const walk = estimates.find((one) => one.pickup_zone_id === zone.pickup_zone_id)?.walk_seconds ?? null;
  const wait = { now: zone.wait_seconds, in5: zone.forecast_5m?.wait_seconds, in10: zone.forecast_10m?.wait_seconds }[time] ?? null;
  return { walk, wait };
}

/** 새로 불러온 뒤에도 고른 구역을 지킨다. 통제됐거나 아직 고르지 않았으면 추천 구역으로 바꾼다. */
export function chooseZone(chosenId: string | null, zones: Zone[], recommendedId: string | null): string | null {
  const openIds = zones.filter((zone) => !zone.is_closed).map((zone) => zone.pickup_zone_id);
  return [chosenId, recommendedId].find((id) => id !== null && openIds.includes(id)) ?? null;
}
