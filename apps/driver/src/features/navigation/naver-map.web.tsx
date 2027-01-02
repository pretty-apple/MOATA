import { color } from '@moata/shared';
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Image, StyleSheet, View } from 'react-native';

import { arrowsOn, type LatLng } from './guide';
import { ARROW, CAR, metersPerPoint, ROUTE, SHEET_OVERLAP, type MapProps } from './map-props';
import { Pin, PIN } from './pin';

const KEY = process.env.EXPO_PUBLIC_NAVER_MAPS_CLIENT_ID;
const DRAWN = '예시 지도';
const DENIED = '예시 지도 · 네이버 지도 인증에 실패했어요';
const FAILED = '예시 지도 · 네이버 지도를 불러오지 못했어요';
// 웹 지도는 정수 배율만 쓰고, 같은 배율이 휴대폰 지도보다 한 단계 크다
const CENTER_LEVEL = 16;
const FOLLOW_LEVEL = 17;
const MARGIN = { top: 110, right: 70, bottom: 50 + SHEET_OVERLAP, left: 70 };

type Overlay = { setMap: (map: object | null) => void };
type Marker = Overlay & { setPosition: (at: object) => void };
type Line = Overlay & { setPath: (path: object[]) => void; setOptions: (options: object) => void };
type NaverView = {
  setCenter: (at: object) => void; setZoom: (level: number) => void; setSize: (size: object) => void; destroy: () => void; getZoom: () => number;
  fitBounds: (points: object[], margin: typeof MARGIN & { maxZoom?: number }) => void;
};
type Maps = {
  Map: new (element: HTMLElement, options: object) => NaverView;
  LatLng: new (lat: number, lng: number) => object;
  Point: new (x: number, y: number) => object;
  Size: new (width: number, height: number) => object;
  Marker: new (options: object) => Marker;
  Polyline: new (options: object) => Line;
  Event: { addListener: (target: object, name: string, listener: () => void) => object; removeListener: (listener: object) => void };
};
type State = { maps: Maps | null; note: string };

let state: State = { maps: null, note: DRAWN };
let isAsked = false;
const listeners = new Set<(next: State) => void>();

function tell(next: State) {
  state = next;
  listeners.forEach((listener) => listener(next));
}

function load() {
  if (isAsked || !KEY) return;
  isAsked = true;
  const page = window as unknown as Record<string, unknown>;
  page.navermap_authFailure = () => tell({ maps: null, note: DENIED });
  const script = document.createElement('script');
  script.src = `https://oapi.map.naver.com/openapi/v3/maps.js?ncpKeyId=${encodeURIComponent(KEY)}`;
  script.onload = () => {
    const maps = (page.naver as { maps?: Maps } | undefined)?.maps ?? null;
    if (state.note === DRAWN) tell({ maps, note: maps ? DRAWN : FAILED });
  };
  script.onerror = () => tell({ maps: null, note: FAILED });
  document.head.append(script);
}

/** 인증에 실패하면 네이버가 지도를 스스로 비우므로, 그 뒤에는 지도를 건드리지 않는다. */
const clean = (work: () => void) => () => {
  if (state.maps) work();
};

export function useNaver(): State {
  const [now, setNow] = useState(state);
  useEffect(() => {
    listeners.add(setNow);
    setNow(state);
    load();
    return () => void listeners.delete(setNow);
  }, []);
  return now;
}

export function NaverMap({ maps, line, stops, car, follow, focus, center }: MapProps & { maps: Maps }) {
  const box = useRef<HTMLDivElement>(null);
  const [view, setView] = useState<NaverView | null>(null);
  const [{ width, height }, setSize] = useState({ width: 0, height: 0 });
  const at = ({ lat, lng }: LatLng) => new maps.LatLng(lat, lng);

  const isReady = width > 0 && height > 0;
  useEffect(() => {
    if (!isReady) return;
    const start = car ?? stops[0] ?? { lat: 37.5133, lng: 127.1 };
    const made = new maps.Map(box.current!, {
      center: at(start), zoom: CENTER_LEVEL, zoomControl: false, mapTypeControl: false, scaleControl: false, mapDataControl: false,
    });
    setView(made);
    return clean(() => {
      setView(null);
      made.destroy();
    });
  }, [maps, isReady]);

  useEffect(() => {
    if (view && isReady) view.setSize(new maps.Size(width, height));
  }, [view, width, height]);

  const shown = focus ?? [...line, ...stops];
  const range = shown.map(({ lat, lng }) => `${lat},${lng}`).join(' ');
  const isFollowing = follow && !!car;
  useEffect(() => {
    if (view && !isFollowing && !center && shown.length) view.fitBounds(shown.map(at), { ...MARGIN, maxZoom: FOLLOW_LEVEL });
  }, [view, isFollowing, range, width, height]);
  useEffect(() => {
    if (view && isFollowing) view.setZoom(FOLLOW_LEVEL);
  }, [view, isFollowing]);
  useEffect(() => {
    if (view && isFollowing) view.setCenter(at(car!));
  }, [view, isFollowing, car?.lat, car?.lng, width, height]);
  useEffect(() => {
    if (!view || !center) return;
    view.setZoom(CENTER_LEVEL);
    view.setCenter(at(center));
  }, [view, center]);

  const [level, setLevel] = useState(CENTER_LEVEL);
  useEffect(() => {
    if (!view) return;
    const read = () => setLevel(view.getZoom());
    read();
    const listener = maps.Event.addListener(view, 'zoom_changed', read);
    return clean(() => maps.Event.removeListener(listener));
  }, [view]);

  const wide = isFollowing ? ROUTE.guiding : ROUTE.overview;
  // 웹 지도에는 경로선 윤곽이 없어 굵은 선 위에 가는 선을 겹친다
  const paths = useRef<Line[]>([]);
  useEffect(() => {
    if (!view) return;
    paths.current = [ROUTE.outlineColor, color.primary].map((strokeColor, zIndex) =>
      new maps.Polyline({ map: view, path: [], strokeColor, strokeOpacity: 1, strokeLineCap: 'round', strokeLineJoin: 'round', zIndex }));
    return clean(() => {
      paths.current.forEach((one) => one.setMap(null));
      paths.current = [];
    });
  }, [view]);
  useEffect(() => paths.current.forEach((one, i) => one.setOptions({ strokeWeight: i ? wide : wide + ROUTE.outline * 2 })), [view, wide]);
  useEffect(() => paths.current.forEach((one) => one.setPath(line.length > 1 ? line.map(at) : [])), [view, line]);
  // 웹 지도의 배율은 휴대폰 지도보다 한 단계 크다
  const arrows = useMemo(() => (line.length > 1 ? arrowsOn(line, ROUTE.arrowGap * metersPerPoint(line[0].lat, level - 1)) : []), [line, level]);

  return (
    <View style={styles.fill} onLayout={({ nativeEvent }) => setSize(nativeEvent.layout)}>
      <div ref={box} style={{ position: 'absolute', inset: 0 }} />
      {view ? arrows.map(({ key, heading, ...spot }) => (
        <Spot key={`${wide}/${level}/${key}`} maps={maps} view={view} at={spot} x={wide / 2} y={wide / 2} level={0}>
          <svg width={wide} height={wide} viewBox="-9 -9 18 18" aria-hidden style={{ display: 'block', transform: `rotate(${heading}deg)` }}><polygon points={ARROW} fill={color.white} /></svg>
        </Spot>
      )) : null}
      {view ? stops.map((stop) => (
        <Spot key={`${stop.name}/${stop.lat}/${stop.lng}`} maps={maps} view={view} at={stop} x={PIN.width / 2} y={PIN.height * PIN.anchor.y} level={stop.active ? 2 : 1}>
          <Pin {...stop} />
        </Spot>
      )) : null}
      {view && car ? (
        <Spot maps={maps} view={view} at={car} x={CAR / 2} y={CAR / 2} level={3}>
          <Image source={require('../../../assets/navigation/car.png')} accessibilityLabel="내 위치" style={{ width: CAR, height: CAR, transform: [{ rotate: `${car.heading}deg` }] }} />
        </Spot>
      ) : null}
    </View>
  );
}

type SpotProps = { maps: Maps; view: NaverView; at: LatLng; x: number; y: number; level: number; children: ReactNode };

/** 지도 위 한 곳에 앱의 그림을 올린다. 지도를 움직여도 그 자리에 붙어 있다. */
function Spot({ maps, view, at: { lat, lng }, x, y, level, children }: SpotProps) {
  const [holder] = useState(() => document.createElement('div'));
  const marker = useRef<Marker | null>(null);
  useEffect(() => {
    const made = new maps.Marker({ map: view, position: new maps.LatLng(lat, lng), icon: { content: holder, anchor: new maps.Point(x, y) }, clickable: false, zIndex: level });
    marker.current = made;
    return clean(() => made.setMap(null));
  }, [view, level]);
  useEffect(() => marker.current?.setPosition(new maps.LatLng(lat, lng)), [lat, lng]);
  return createPortal(children, holder);
}

const styles = StyleSheet.create({ fill: { flex: 1, overflow: 'hidden', backgroundColor: color.line } });
