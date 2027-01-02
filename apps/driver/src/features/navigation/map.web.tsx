import { color, size, Text } from '@moata/shared';
import { useState } from 'react';
import { Image, StyleSheet, View } from 'react-native';

import { arrowsOn, type LatLng } from './guide';
import { ARROW, arrowStretch, CAR, CAR_3D, CENTER_ZOOM, EYE, FOLLOW, followPadding, metersPerPoint, overviewCamera, placeOnTilted, placeOnScreen, ROUTE, SHEET_OVERLAP, type MapProps } from './map-props';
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

const GROUND = 3000; // 기울인 땅 한 변(px). 화면 위쪽 끝까지 덮는 크기
const BEHIND = 700; // 차 뒤쪽 땅(px). 눈보다 뒤로 가면 브라우저가 겹치는 순서를 틀린다

const meters = ({ lat, lng }: LatLng) => ({ x: (lng - STADIUM.lng) * 88_200, y: (lat - STADIUM.lat) * 111_195 });
const CELL = 46;
const SEEN = 420;

function gap(point: { x: number; y: number }, road: { x: number; y: number }[]) {
  let least = Infinity;
  for (let i = 1; i < road.length; i++) {
    const [a, b] = [road[i - 1], road[i]];
    const [dx, dy] = [b.x - a.x, b.y - a.y];
    const part = Math.min(1, Math.max(0, ((point.x - a.x) * dx + (point.y - a.y) * dy) / (dx * dx + dy * dy || 1)));
    least = Math.min(least, Math.hypot(point.x - a.x - dx * part, point.y - a.y - dy * part));
  }
  return least;
}

const CLEAR: [{ x: number; y: number }[], number][] = [
  ...BIG_ROADS.map((road): [{ x: number; y: number }[], number] => [road.map(meters), 46]),
  ...SMALL_ROADS.map((road): [{ x: number; y: number }[], number] => [road.map(meters), 32]),
  [STREAM.map(meters), 52],
];

/** 그림 지도에 세울 예시 건물. 길과 안내 경로는 비워 둔다. 같은 자리에는 늘 같은 건물이 선다. */
function blocksNear(car: LatLng & { heading: number }, line: LatLng[]) {
  const here = meters(car);
  const turn = (car.heading * Math.PI) / 180;
  const passed = [here, { x: here.x - Math.sin(turn) * 200, y: here.y - Math.cos(turn) * 200 }]; // 지나온 길은 그리지 않지만 건물도 세우지 않는다
  const clear = [...CLEAR, [line.map(meters), 40] as const, [passed, 40] as const];
  const blocks: { corners: LatLng[]; tall: number }[] = [];
  for (let i = Math.floor((here.x - SEEN) / CELL); i * CELL < here.x + SEEN; i++) {
    for (let j = Math.floor((here.y - SEEN) / CELL); j * CELL < here.y + SEEN; j++) {
      const middle = { x: (i + 0.5) * CELL, y: (j + 0.5) * CELL };
      const inPark = Math.hypot(middle.x + 20, middle.y) < 420;
      if (inPark || clear.some(([road, far]) => gap(middle, road) < far)) continue;
      const dice = Math.abs(Math.sin(i * 127.1 + j * 311.7) * 43_758.5) % 1;
      const [w, d] = [13 + dice * 6, 19 - dice * 6];
      const corner = (x: number, y: number) => at(STADIUM.lat + (middle.y + y) / 111_195, STADIUM.lng + (middle.x + x) / 88_200);
      blocks.push({ corners: [corner(-w, -d), corner(w, -d), corner(w, d), corner(-w, d)], tall: 7 + dice * 14 });
    }
  }
  return blocks;
}

function Blocks({ car, line, width, height }: { car: LatLng & { heading: number }; line: LatLng[]; width: number; height: number }) {
  const shapes = blocksNear(car, line).flatMap(({ corners, tall }) => {
    const low = corners.map((one) => placeOnTilted(one, car, width, height));
    const top = corners.map((one) => placeOnTilted(one, car, width, height, tall));
    if ([...low, ...top].some((one) => !one)) return [];
    const text = (points: typeof low) => points.map((one) => `${one!.x},${one!.y}`).join(' ');
    const walls = corners.map((_, i) => [i, (i + 1) % 4]).map(([a, b]) => ({ near: low[a]!.near + low[b]!.near, points: text([low[a], low[b], top[b], top[a]]) }));
    return [{ near: Math.max(...low.map((one) => one!.near)), walls: walls.sort((a, b) => a.near - b.near), roof: text(top) }];
  });
  return (
    <svg width={width} height={height} aria-hidden style={{ position: 'absolute' }}>
      {shapes.sort((a, b) => a.near - b.near).map(({ walls, roof }) => (
        <g key={roof} strokeLinejoin="round">
          {walls.map(({ points }, i) => <polygon key={i} points={points} fill={i === 3 ? '#C9C5D6' : '#BBB6CB'} />)}
          <polygon points={roof} fill="#DEDBE8" stroke="#D2CEDF" />
        </g>
      ))}
    </svg>
  );
}

/** 네이버 지도 키가 있으면 진짜 지도를, 없거나 불러오지 못하면 그림 지도를 보인다. */
export function NavigationMap(props: MapProps) {
  const naver = useNaver();
  return naver.maps ? <NaverMap maps={naver.maps} {...props} /> : <DrawnMap note={naver.note} {...props} />;
}

function DrawnMap({ note, line, stops, car, follow, focus, center }: MapProps & { note: string }) {
  const [{ width, height }, setSize] = useState({ width: 0, height: 0 });
  const overview = overviewCamera(focus ?? [...line, ...stops], width || 1, height || undefined);
  const driver = follow ? car : null;
  const near = driver ?? center;
  const camera = near ? { latitude: near.lat, longitude: near.lng, zoom: driver ? FOLLOW.zoom : CENTER_ZOOM } : overview;
  const ground = driver ? { width: GROUND, height: GROUND + SHEET_OVERLAP } : { width, height };
  const draw = (point: LatLng) => placeOnScreen(point, camera, ground.width, ground.height);
  const place = (point: LatLng) => (driver ? placeOnTilted(point, driver, width, height) : placeOnScreen(point, camera, width, height));
  const path = (points: LatLng[]) => points.map(draw).map(({ x, y }) => `${x},${y}`).join(' ');
  const zoomed = 2 ** (camera.zoom - 14) * (driver ? 0.55 : 1);
  const wide = driver ? ROUTE.guiding : ROUTE.overview;
  const arrows = arrowsOn(line, ROUTE.arrowGap * metersPerPoint(camera.latitude, camera.zoom));
  const stadium = draw(STADIUM);
  const landmark = place(STADIUM);
  const here = car && place(car);
  return (
    <View style={styles.map} onLayout={({ nativeEvent }) => setSize(nativeEvent.layout)}>
      {width ? (
        <div
          style={driver ? {
            position: 'absolute', left: (width - GROUND) / 2, top: (height - SHEET_OVERLAP + followPadding(height) - GROUND) / 2, width: GROUND, height: GROUND / 2 + BEHIND,
            overflow: 'hidden', transformOrigin: `50% ${GROUND / 2}px`, transform: `perspective(${EYE}px) rotateX(${FOLLOW.tilt}deg)`,
          } : { position: 'absolute', inset: 0 }}>
          <svg
            width={ground.width} height={driver ? GROUND : height} aria-hidden
            style={{ position: 'absolute', transform: driver ? `rotate(${-driver.heading}deg)` : undefined }}>
            <polyline points={path(STREAM)} fill="none" stroke={color.border} strokeWidth={16 * zoomed} strokeLinejoin="round" />
            <polygon points={path(PARK)} fill={color.tint} />
            {SMALL_ROADS.map((road, i) => <polyline key={i} points={path(road)} fill="none" stroke={color.white} strokeWidth={5 * zoomed} />)}
            {BIG_ROADS.map((road, i) => <polyline key={i} points={path(road)} fill="none" stroke={color.white} strokeWidth={12 * zoomed} strokeLinejoin="round" />)}
            <ellipse cx={stadium.x} cy={stadium.y} rx={17 * zoomed} ry={21 * zoomed} fill={color.white} stroke={color.border} strokeWidth={5 * zoomed} />
            {line.length > 1 ? [{ stroke: ROUTE.outlineColor, strokeWidth: wide + ROUTE.outline * 2 }, { stroke: color.primary, strokeWidth: wide }].map((look) => (
              <polyline key={look.stroke} points={path(line)} fill="none" {...look} strokeLinejoin="round" strokeLinecap="round" />
            )) : null}
            {arrows.map(({ key, heading, ...spot }) => {
              const { x, y } = draw(spot);
              return <polygon key={key} points={ARROW} fill={color.white} transform={`translate(${x} ${y}) rotate(${heading}) scale(${wide / 18} ${(wide / 18) * (driver ? arrowStretch(heading, driver.heading) : 1)})`} />;
            })}
          </svg>
        </div>
      ) : null}
      {width && driver ? <Blocks car={driver} line={line} width={width} height={height} /> : null}
      {width && landmark ? <Text style={[styles.landmark, { left: landmark.x - 60, top: landmark.y + (driver ? 0 : 24 * zoomed) }]}>종합운동장</Text> : null}
      {here && driver ? (
        <Image source={require('../../../assets/navigation/car-3d.png')} accessibilityLabel="내 위치" style={{ position: 'absolute', zIndex: 1, width: CAR_3D, height: CAR_3D, left: here.x - CAR_3D / 2, top: here.y - CAR_3D / 2 }} />
      ) : here ? <Image source={require('../../../assets/navigation/car.png')} accessibilityLabel="내 위치" style={[styles.car, { left: here.x - CAR / 2, top: here.y - CAR / 2, transform: [{ rotate: `${car.heading}deg` }] }]} /> : null}
      {width ? stops.map((stop) => {
        const spot = place(stop);
        if (!spot) return null;
        const { x, y } = spot;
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
  car: { position: 'absolute', width: CAR, height: CAR },
  example: { position: 'absolute', left: 12, bottom: SHEET_OVERLAP + 10, overflow: 'hidden', paddingHorizontal: 10, paddingVertical: 5, borderRadius: 12, backgroundColor: color.white, fontSize: size.note, fontWeight: '600', color: color.sub },
});
