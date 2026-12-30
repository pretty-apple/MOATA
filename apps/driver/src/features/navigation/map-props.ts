import type { LatLng } from './guide';

export type MapStop = LatLng & { name: string; order?: number; active: boolean };
export type MapProps = { line: LatLng[]; stops: MapStop[]; car: (LatLng & { heading: number }) | null; follow: boolean; moveMs: number; height?: number };

export const OVERVIEW_HEIGHT = 204;
export const SHEET_OVERLAP = 18;
const METERS_PER_DEGREE = 111_195;
const METERS_PER_POINT_AT_ZOOM_0 = 78_271.5;

export function overviewCamera(points: LatLng[], width: number, height = OVERVIEW_HEIGHT) {
  const lats = points.map((p) => p.lat);
  const lngs = points.map((p) => p.lng);
  const [south, north, west, east] = [Math.min(...lats), Math.max(...lats), Math.min(...lngs), Math.max(...lngs)];
  const middle = (south + north) / 2;
  const scale = Math.cos((middle * Math.PI) / 180);
  const [tall, wide] = [(north - south) * 1.95 + 0.002, ((east - west) * 1.6 + 0.002) * scale];
  const metersPerPoint = METERS_PER_DEGREE * Math.max(tall / (height - SHEET_OVERLAP), wide / width);
  return {
    latitude: middle + tall * 0.1, longitude: (west + east) / 2,
    zoom: Math.log2((METERS_PER_POINT_AT_ZOOM_0 * scale) / metersPerPoint), bearing: 0, tilt: 0,
  };
}
