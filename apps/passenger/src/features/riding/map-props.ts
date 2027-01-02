export type LatLng = { lat: number; lng: number };
export type Pin = LatLng & { name: string; order: number; isMine: boolean };
export type Follow = { me: LatLng | null; heading: number | null; carName: string; isStill: boolean; cover: number };
export type MapProps = { line: LatLng[]; trail?: LatLng[][]; pins: Pin[]; car: LatLng | null; fit: number; height: number; follow?: Follow; isPlain?: boolean };
export type PinMapProps = { center: LatLng; onLift: () => void; onMove: (at: LatLng) => void };

const LOWEST = 204;
const SHARE = 492 / 844;
export const BAR_HEIGHT = 48;
export const SHEET_OVERLAP = 18;
const SHEET_LEFT = 160;
const METERS_PER_DEGREE = 111_195;
const METERS_PER_POINT_AT_ZOOM_0 = 78_271.5;

const STADIUM = { lat: 37.5153, lng: 127.073 };

export const mapStart = (here: LatLng | null) => (here && here.lat > 33 && here.lat < 39 && here.lng > 124 && here.lng < 132 ? here : STADIUM);

export function mapHeight(wanted: number | null, area: number, needed = 0) {
  const lowest = Math.max(area > 0 ? Math.min(LOWEST, area / 3) : LOWEST, Math.min(needed, area - SHEET_LEFT));
  return Math.max(lowest, Math.min(wanted ?? area * SHARE, area - SHEET_LEFT));
}

export function overviewCamera(points: LatLng[], width: number, height: number) {
  if (!points.length || height <= SHEET_OVERLAP) return null;
  const lats = points.map((p) => p.lat);
  const lngs = points.map((p) => p.lng);
  const [south, north, west, east] = [Math.min(...lats), Math.max(...lats), Math.min(...lngs), Math.max(...lngs)];
  const middle = (south + north) / 2;
  const scale = Math.cos((middle * Math.PI) / 180);
  const [tall, wide] = [(north - south) * 1.95 + 0.002, ((east - west) * 1.6 + 0.002) * scale];
  const metersPerPoint = METERS_PER_DEGREE * Math.max(tall / (height - SHEET_OVERLAP), wide / width);
  return { latitude: middle + tall * 0.1, longitude: (west + east) / 2, zoom: Math.log2((METERS_PER_POINT_AT_ZOOM_0 * scale) / metersPerPoint) };
}
