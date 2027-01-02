import type { LatLng } from './guide';

export type MapStop = LatLng & { name: string; order?: number; active: boolean };
export type MapProps = {
  line: LatLng[]; stops: MapStop[]; car: (LatLng & { heading: number }) | null; follow: boolean; moveMs: number; height?: number;
  focus?: LatLng[]; center?: LatLng | null;
};

export const OVERVIEW_HEIGHT = 204;
export const SHEET_OVERLAP = 18;
export const CENTER_ZOOM = 15.5;
const METERS_PER_DEGREE = 111_195;
const METERS_PER_POINT_AT_ZOOM_0 = 78_271.5;

export const metersPerPoint = (lat: number, zoom: number) => (METERS_PER_POINT_AT_ZOOM_0 * Math.cos((lat * Math.PI) / 180)) / 2 ** zoom;

export function placeOnScreen({ lat, lng }: LatLng, camera: { latitude: number; longitude: number; zoom: number }, width: number, height: number) {
  const scale = Math.cos((camera.latitude * Math.PI) / 180);
  const points = (METERS_PER_DEGREE * 2 ** camera.zoom) / (METERS_PER_POINT_AT_ZOOM_0 * scale);
  return { x: width / 2 + (lng - camera.longitude) * scale * points, y: (height - SHEET_OVERLAP) / 2 - (lat - camera.latitude) * points };
}

// 길 안내 중에는 차 뒤쪽 위에서 비스듬히 내려다본다. 차는 화면 아래쪽에 두어 앞길을 넓게 보인다
export const FOLLOW = { zoom: 17.2, tilt: 55 };
// 자동차 그림에는 보라색 테두리의 하얀 원이 함께 들어 있다. 길 안내용은 기울인 지도에 맞춰 바닥에 눕힌 원이다
export const CAR_3D = 123;
export const CAR = 72;
// 길 안내 중에는 전체 보기보다 경로선을 굵게 그린다
export const ROUTE = { guiding: 24, overview: 12, outline: 4, outlineColor: '#5B43BE', arrowGap: 64 };
/** 진행 방향(위)을 보는 세모. 굵기 18인 경로선에 맞춘 크기다. */
export const ARROW = '0,-7 5.2,6 0,3.2 -5.2,6';
/** 기울인 지도에 눕힌 세모가 눌려 보이지 않게 하는 길이 배율. 어느 쪽을 보든 화면에서는 원래 모양이 된다. */
export function arrowStretch(heading: number, carHeading: number) {
  const turn = ((heading - carHeading) * Math.PI) / 180;
  const flat = Math.cos((FOLLOW.tilt * Math.PI) / 180);
  return Math.hypot(Math.cos(turn), Math.sin(turn) * flat) / Math.hypot(Math.sin(turn), Math.cos(turn) * flat);
}
export const followPadding = (height = OVERVIEW_HEIGHT) => Math.round(height * 0.3);
/** 그림 지도의 눈높이(px). CSS perspective와 같은 값을 쓴다. */
export const EYE = 900;

/** 차를 기준으로 기울인 화면에서의 자리. above는 땅에서 띄운 높이(m), 눈 뒤에 있으면 null이다. */
export function placeOnTilted(point: LatLng, car: LatLng & { heading: number }, width: number, height: number, above = 0) {
  const flat = placeOnScreen(point, { latitude: car.lat, longitude: car.lng, zoom: FOLLOW.zoom }, 0, SHEET_OVERLAP);
  const [turn, tilt] = [(-car.heading * Math.PI) / 180, (FOLLOW.tilt * Math.PI) / 180];
  const x = flat.x * Math.cos(turn) - flat.y * Math.sin(turn);
  const y = flat.x * Math.sin(turn) + flat.y * Math.cos(turn);
  const up = (above * 2 ** FOLLOW.zoom) / (METERS_PER_POINT_AT_ZOOM_0 * Math.cos((car.lat * Math.PI) / 180));
  const near = y * Math.sin(tilt) + up * Math.cos(tilt);
  if (near > EYE * 0.8) return null;
  const scale = EYE / (EYE - near);
  return { x: width / 2 + x * scale, y: (height - SHEET_OVERLAP + followPadding(height)) / 2 + (y * Math.cos(tilt) - up * Math.sin(tilt)) * scale, near };
}

export function overviewCamera(points: LatLng[], width: number, height = OVERVIEW_HEIGHT) {
  const lats = points.map((p) => p.lat);
  const lngs = points.map((p) => p.lng);
  const [south, north, west, east] = [Math.min(...lats), Math.max(...lats), Math.min(...lngs), Math.max(...lngs)];
  const middle = (south + north) / 2;
  const scale = Math.cos((middle * Math.PI) / 180);
  const [tall, wide] = [(north - south) * 1.95 + 0.002, ((east - west) * 1.6 + 0.002) * scale];
  const spread = METERS_PER_DEGREE * Math.max(tall / (height - SHEET_OVERLAP), wide / width);
  return {
    latitude: middle + tall * 0.1, longitude: (west + east) / 2,
    zoom: Math.log2((METERS_PER_POINT_AT_ZOOM_0 * scale) / spread), bearing: 0, tilt: 0,
  };
}
