import type { LatLng } from '../riding/map-props.ts';
import { bearing, metersBetween } from './find.ts';

const BUTTON_METERS = 100;
const PIECE_PX = 200;
const [USABLE_METERS, CLOSE_METERS, WAIT_MS] = [50, 10, 8000];

type Near = { ride: string; isArrived: boolean; me: LatLng | null; car: LatLng | null };

export const nextButton = (shown: string | null, { ride, isArrived, me, car }: Near) =>
  shown === ride || (isArrived && (!me || !car || metersBetween(me, car) <= BUTTON_METERS)) ? ride : null;

export function dateWords(value: unknown) {
  const [, year, month, hour] = (typeof value === 'string' && /^(\d{4})-(0[1-9]|1[0-2])(?:-\d{2}(?: ([01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?)?)?(?![\d<])/.exec(value)) || [];
  const taken = year ? `${year}년 ${Number(month)}월에` : '예전에';
  const isNight = hour !== undefined && (Number(hour) >= 19 || Number(hour) < 6);
  return `${taken} 찍은 사진이라 지금과 다를 수 있어요. 내 택시는 사진에 보이지 않아요.${isNight ? ' 밤에 찍은 사진이에요.' : ''}`;
}

type Spot = LatLng & { pan: number; photodate: unknown };
type Photo = { phase: 'NO_CAR' | 'LOADING' | 'PHOTO' | 'MAP'; car: LatLng | null; me: LatLng | null; pan: number | null; words: string };

const isWithin = (value: unknown, limit: number) => typeof value === 'number' && Math.abs(value) <= limit;

function read(raw: string): { type?: unknown } & Partial<Spot> {
  try {
    return JSON.parse(raw) ?? {};
  } catch {
    return {};
  }
}

export function createPhoto(canLoad: boolean) {
  const listeners = new Set<() => void>();
  let state: Photo = { phase: 'NO_CAR', car: null, me: null, pan: null, words: '' };
  let timer: ReturnType<typeof setTimeout> | undefined;
  let isClosed = false;
  const set = (patch: Partial<Photo>) => {
    if (isClosed) return;
    state = { ...state, ...patch };
    listeners.forEach((notify) => notify());
  };
  const fail = () => {
    clearTimeout(timer);
    set({ phase: 'MAP' });
  };
  return {
    get: () => state,
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
    see(car: LatLng | null, me: LatLng | null) {
      if (isClosed || state.phase !== 'NO_CAR' || !car) return;
      set({ phase: canLoad ? 'LOADING' : 'MAP', car, me });
      if (canLoad) timer = setTimeout(fail, WAIT_MS);
    },
    hear(raw: string) {
      const { type, lat, lng, pan, photodate } = read(raw);
      const { phase, car, me } = state;
      if (phase !== 'LOADING' && phase !== 'PHOTO') return;
      if (type === 'DENIED' || type === 'BLANK' || (type === 'FAILED' && phase === 'LOADING')) return fail();
      if (type !== 'PHOTO' || !isWithin(lat, 90) || !isWithin(lng, 180) || !isWithin(pan, 360)) return;
      const words = dateWords(photodate);
      if (phase === 'PHOTO') return set({ words });
      const away = metersBetween({ lat, lng } as LatLng, car!);
      if (away > USABLE_METERS) return fail();
      clearTimeout(timer);
      set({ phase: 'PHOTO', words, pan: away > CLOSE_METERS ? pan! : me && bearing(me, car!) });
    },
    fail,
    close() {
      isClosed = true;
      clearTimeout(timer);
    },
  };
}

export const baseUrlOf = (isDev: boolean, api: string | undefined) => (isDev ? 'http://localhost:8000' : /^https?:\/\/[^/?#]+/.exec(api ?? '')?.[0] ?? '');

export const isOwnPage = (url: string, baseUrl: string) => [baseUrl, `${baseUrl}/`, 'about:blank'].includes(url);

export const pageOf = (key: string, { lat, lng }: LatLng) => `<!doctype html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1"><style>html,body,#photo{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><div id="photo"></div><script>
const say = (message) => window.ReactNativeWebView.postMessage(JSON.stringify(message));
window.navermap_authFailure = () => say({ type: 'DENIED' });
let isSettled = false;
const pieces = new PerformanceObserver((list) => list.getEntries().forEach(({ initiatorType, name }) => {
  if (initiatorType !== 'img' && initiatorType !== 'css') return;
  const piece = new Image();
  piece.onload = () => {
    if (piece.naturalWidth < ${PIECE_PX}) return;
    isSettled = true;
    pieces.disconnect();
  };
  piece.onerror = () => {
    if (isSettled) return;
    isSettled = true;
    pieces.disconnect();
    say({ type: 'BLANK' });
  };
  piece.src = name;
}));
pieces.observe({ type: 'resource', buffered: true });
function start() {
  const size = () => new naver.maps.Size(innerWidth, innerHeight);
  const car = new naver.maps.LatLng(${Number(lat)}, ${Number(lng)});
  const view = new naver.maps.Panorama('photo', { position: car, flightSpot: false, size: size() });
  window.look = (pan) => view.setPov({ pan, tilt: 0, fov: 100 });
  addEventListener('resize', () => view.setSize(size()));
  naver.maps.Event.addListener(view, 'pano_status', (status) => {
    const spot = status === 'OK' && view.getLocation();
    if (!spot) return say({ type: 'FAILED' });
    const toCar = view.getProjection().fromCoordToPov(car);
    say({ type: 'PHOTO', lat: spot.coord.lat(), lng: spot.coord.lng(), pan: toCar ? toCar.pan : 0, photodate: spot.photodate });
  });
}
const script = document.createElement('script');
script.src = 'https://oapi.map.naver.com/openapi/v3/maps.js?submodules=panorama&ncpKeyId=' + encodeURIComponent(${JSON.stringify(key).replace(/</g, '\\u003c')});
script.onerror = () => say({ type: 'FAILED' });
script.onload = () => {
  if (!window.naver || !naver.maps) return say({ type: 'FAILED' });
  if (naver.maps.Panorama) start();
  else naver.maps.onJSContentLoaded = start;
};
document.head.append(script);
</script></body></html>`;
