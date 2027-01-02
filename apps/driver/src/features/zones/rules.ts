import { metersBetween, type LatLng } from '../navigation/guide.ts';

export type Zone = LatLng & { pickup_zone_id: string; name: string; is_closed?: boolean };

const NEAR_METERS = 5000;
const JAMSIL = { lat: 37.5128, lng: 127.0745 };

export function nearestZone(zones: Zone[], from: LatLng | null): Zone | null {
  if (!from) return null;
  const open = zones.filter((zone) => !zone.is_closed && metersBetween(zone, from) <= NEAR_METERS);
  return open.reduce<Zone | null>((best, zone) => (best && metersBetween(best, from) <= metersBetween(zone, from) ? best : zone), null);
}

export function focusOf(zones: Zone[], from: LatLng | null): LatLng[] {
  if (!from) return zones.length ? zones : [JAMSIL];
  return [from, ...zones.filter((zone) => metersBetween(zone, from) <= NEAR_METERS)];
}
