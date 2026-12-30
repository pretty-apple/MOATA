import type { LatLng, Pin } from '../riding/map-props.ts';
import type { Guide } from './guide.ts';

/** 서버가 보낸 인코딩 문자열(소수 5자리)을 좌표로 푼다. 깨진 값이면 일부만 그리지 않고 비운다. */
export function decodePolyline(text: string | null | undefined): LatLng[] {
  if (!text) return [];
  const line: LatLng[] = [];
  let [at, lat, lng] = [0, 0, 0];
  const next = () => {
    let [value, shift, part] = [0, 0, 0];
    do {
      part = text.charCodeAt(at++) - 63;
      if (!(part >= 0 && part < 64) || shift > 25) return NaN;
      value |= (part & 31) << shift;
      shift += 5;
    } while (part >= 32);
    return value & 1 ? ~(value >> 1) : value >> 1;
  };
  while (at < text.length) {
    lat += next();
    lng += next();
    if (!(Math.abs(lat) <= 90e5 && Math.abs(lng) <= 180e5)) return [];
    line.push({ lat: lat / 1e5, lng: lng / 1e5 });
  }
  return line;
}

const isWithin = (value: unknown, limit: number) => typeof value === 'number' && Math.abs(value) <= limit;

/** 지도에 그릴 걷는 길과 승차 지점. 길이 없으면 직선을 대신 그리지 않는다. 승차 지점의 좌표가 잘못됐으면 null. */
export function walkMap({ pickup, walk_polyline }: Pick<Guide, 'pickup' | 'walk_polyline'>): { line: LatLng[]; pins: Pin[] } | null {
  if (!isWithin(pickup.lat, 90) || !isWithin(pickup.lng, 180)) return null;
  const line = decodePolyline(walk_polyline);
  return { line: line.length > 1 ? line : [], pins: [{ lat: pickup.lat, lng: pickup.lng, name: `${pickup.name} ${pickup.bay_name}`, order: 1, isMine: true }] };
}
