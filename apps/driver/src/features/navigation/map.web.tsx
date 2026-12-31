import { color, size, Text } from '@moata/shared';
import { useState } from 'react';
import { Image, StyleSheet, View } from 'react-native';

import type { LatLng } from './guide';
import { CENTER_ZOOM, overviewCamera, placeOnScreen, SHEET_OVERLAP, type MapProps } from './map-props';
import { NaverMap, useNaver } from './naver-map.web';
import { Pin, PIN } from './pin';

const at = (lat: number, lng: number): LatLng => ({ lat, lng });
const BIG_ROADS = [
  [at(37.5078, 127.045), at(37.5108, 127.0735), at(37.5145, 127.107)],
  [at(37.4955, 127.0705), at(37.5108, 127.0735), at(37.5165, 127.0795), at(37.5245, 127.088)],
  [at(37.5205, 127.055), at(37.5195, 127.073), at(37.5235, 127.09)],
];
const SMALL_ROADS = [
  [at(37.5065, 127.072), at(37.5095, 127.1)],
  [at(37.5035, 127.0715), at(37.5055, 127.1)],
  [at(37.5, 127.079), at(37.5135, 127.0765)],
  [at(37.499, 127.084), at(37.516, 127.0805)],
  [at(37.498, 127.089), at(37.518, 127.0855)],
  [at(37.5, 127.06), at(37.5165, 127.0555)],
  [at(37.502, 127.052), at(37.513, 127.0485)],
];
const STREAM = [at(37.4955, 127.0665), at(37.508, 127.067), at(37.5165, 127.0675), at(37.5225, 127.0655)];
const PARK = [at(37.5185, 127.0692), at(37.519, 127.0765), at(37.5165, 127.0787), at(37.512, 127.0742), at(37.5117, 127.0695)];
const STADIUM = at(37.5158, 127.0728);

/** 네이버 지도 키가 있으면 진짜 지도를, 없거나 불러오지 못하면 그림 지도를 보인다. */
export function NavigationMap(props: MapProps) {
  const naver = useNaver();
  return naver.maps ? <NaverMap maps={naver.maps} {...props} /> : <DrawnMap note={naver.note} {...props} />;
}

function DrawnMap({ note, line, stops, car, follow, focus, center }: MapProps & { note: string }) {
  const [{ width, height }, setSize] = useState({ width: 0, height: 0 });
  const overview = overviewCamera(focus ?? [...line, ...stops], width || 1, height || undefined);
  const near = follow && car ? car : center;
  const camera = near ? { latitude: near.lat, longitude: near.lng, zoom: CENTER_ZOOM } : overview;
  const place = (point: LatLng) => placeOnScreen(point, camera, width, height);
  const path = (points: LatLng[]) => points.map(place).map(({ x, y }) => `${x},${y}`).join(' ');
  const zoomed = 2 ** (camera.zoom - 14);
  const stadium = place(STADIUM);
  const here = car && place(car);
  return (
    <View style={styles.map} onLayout={({ nativeEvent }) => setSize(nativeEvent.layout)}>
      {width ? (
        <svg width={width} height={height} aria-hidden style={{ position: 'absolute' }}>
          <polyline points={path(STREAM)} fill="none" stroke={color.border} strokeWidth={16 * zoomed} strokeLinejoin="round" />
          <polygon points={path(PARK)} fill={color.tint} />
          {SMALL_ROADS.map((road, i) => <polyline key={i} points={path(road)} fill="none" stroke={color.white} strokeWidth={5 * zoomed} />)}
          {BIG_ROADS.map((road, i) => <polyline key={i} points={path(road)} fill="none" stroke={color.white} strokeWidth={12 * zoomed} strokeLinejoin="round" />)}
          <ellipse cx={stadium.x} cy={stadium.y} rx={17 * zoomed} ry={21 * zoomed} fill={color.white} stroke={color.border} strokeWidth={5 * zoomed} />
          {line.length > 1 ? <polyline points={path(line)} fill="none" stroke={color.primary} strokeWidth={8} strokeLinejoin="round" strokeLinecap="round" /> : null}
        </svg>
      ) : null}
      {width ? <Text style={[styles.landmark, { left: stadium.x - 60, top: stadium.y + 24 * zoomed }]}>종합운동장</Text> : null}
      {here ? <Image source={require('../../../assets/navigation/car.png')} accessibilityLabel="내 위치" style={[styles.car, { left: here.x - 28, top: here.y - 28, transform: [{ rotate: `${car.heading}deg` }] }]} /> : null}
      {width ? stops.map((stop) => {
        const { x, y } = place(stop);
        return (
          <View key={`${stop.name}/${stop.lat}/${stop.lng}`} style={{ position: 'absolute', left: x - PIN.width / 2, top: y - PIN.height * PIN.anchor.y, zIndex: stop.active ? 1 : 0 }}>
            <Pin {...stop} />
          </View>
        );
      }) : null}
      <Text style={styles.example}>{note}</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  map: { flex: 1, overflow: 'hidden', backgroundColor: color.line },
  landmark: { position: 'absolute', width: 120, textAlign: 'center', fontSize: size.note, fontWeight: '700', color: color.sub },
  car: { position: 'absolute', width: 56, height: 56 },
  example: { position: 'absolute', left: 12, bottom: SHEET_OVERLAP + 10, overflow: 'hidden', paddingHorizontal: 10, paddingVertical: 5, borderRadius: 12, backgroundColor: color.white, fontSize: size.note, fontWeight: '600', color: color.sub },
});
