import { addNaverMapAuthFailureListener, NaverMapMarkerOverlay, NaverMapPathOverlay, NaverMapView, type NaverMapViewRef } from '@mj-studio/react-native-naver-map';
import { color, Failure } from '@moata/shared';
import { useEffect, useMemo, useRef, useState } from 'react';
import { StyleSheet, useWindowDimensions, View } from 'react-native';

import { arrowsOn, type LatLng } from './guide';
import { arrowStretch, CAR, CAR_3D, CENTER_ZOOM, FOLLOW, followPadding, metersPerPoint, overviewCamera, ROUTE, SHEET_OVERLAP, type MapProps } from './map-props';
import { Pin, PIN } from './pin';

const REASONS: Record<string, string> = {
  800: '앱에 지도 키가 없어요. apps/driver/.env.local에 NAVER_MAPS_CLIENT_ID를 적고, apps/driver에서 npx expo prebuild --clean을 실행한 뒤 앱을 다시 빌드해 주세요.',
  401: '지도 키가 틀렸거나 네이버 콘솔에 앱 ID(com.moata.driver)가 등록되지 않았어요.',
  429: '네이버 콘솔에서 Dynamic Map이 꺼져 있거나 사용량을 넘었어요.',
};

const PADDING = { bottom: SHEET_OVERLAP };
const MIDDLE = { x: 0.5, y: 0.5 };
// 경로선 굵기에 대한 세모 그림(여백 포함)의 너비
const ARROW_RATIO = 0.92;

const coord = ({ lat, lng }: LatLng) => ({ latitude: lat, longitude: lng });

export function NavigationMap({ line, stops, car, follow, moveMs, height, focus, center }: MapProps) {
  const [listening, setListening] = useState(false);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState<string>();
  useEffect(() => {
    const subscription = addNaverMapAuthFailureListener(({ code, message }) =>
      setError(`${REASONS[code] ?? message} (${code})`));
    setListening(true);
    return () => {
      try {
        subscription.remove();
      } catch (e) {
        console.warn(e);
      }
    };
  }, []);
  const coords = useMemo(() => line.map(coord), [line]);
  const { width } = useWindowDimensions();
  const overview = useMemo(() => overviewCamera(focus ?? [...line, ...stops], width, height), [line, stops, focus, width, height]);
  // 고른 자리가 있으면 시트 높이가 바뀌어도 전체 보기로 돌아가지 않는다
  const still = useMemo(() => (center ? { ...coord(center), zoom: CENTER_ZOOM, bearing: 0, tilt: 0 } : overview), [center, overview]);
  const isFollowing = follow && !!car;
  const padding = useMemo(() => (isFollowing ? { ...PADDING, top: followPadding(height) } : PADDING), [isFollowing, height]);
  // 경로선 무늬로 넣으면 선을 따라 늘어나고 지도를 기울일 때 눌려서, 세모를 하나씩 놓는다
  const routeWidth = isFollowing ? ROUTE.guiding : ROUTE.overview;
  const zoom = isFollowing ? FOLLOW.zoom : still.zoom;
  const arrows = useMemo(() => (line.length > 1 ? arrowsOn(line, ROUTE.arrowGap * metersPerPoint(line[line.length - 1].lat, zoom)) : []), [line, zoom]);
  const map = useRef<NaverMapViewRef>(null);
  useEffect(() => {
    if (center) map.current?.animateCameraTo({ ...coord(center), zoom: CENTER_ZOOM, duration: 300 });
  }, [center]);
  if (error) return <View style={styles.failure}><Failure>{error}</Failure></View>;
  if (!listening) return null;
  return (
    <NaverMapView
      ref={map}
      onInitialized={() => setReady(true)}
      style={styles.map}
      camera={isFollowing ? { ...coord(car), ...FOLLOW, bearing: car.heading } : still}
      animationDuration={isFollowing ? moveMs : 300} animationEasing={isFollowing ? 'Linear' : 'EaseOut'}
      isUseTextureViewAndroid isShowZoomControls={false} isShowLocationButton={false} isShowScaleBar={false} mapPadding={padding}
      locationOverlay={car && !isFollowing ? {
        isVisible: true, position: coord(car), bearing: car.heading, circleRadius: 0,
        image: require('../../../assets/navigation/car.png'), imageWidth: CAR, imageHeight: CAR,
      } : { isVisible: false }}>
      {/* 지도가 준비되기 전에 그림을 넣었다 빼면 안드로이드 라이브러리가 앱을 끈다 */}
      {ready && coords.length > 1 ? (
        <NaverMapPathOverlay
          coords={coords} width={routeWidth} color={color.primary} outlineWidth={ROUTE.outline} outlineColor={ROUTE.outlineColor}
        />
      ) : null}
      {ready ? arrows.map(({ key, heading, ...spot }) => (
        <NaverMapMarkerOverlay
          key={`arrow/${key}`} {...coord(spot)} image={require('../../../assets/navigation/route-arrow.png')} anchor={MIDDLE} isFlatEnabled angle={heading}
          width={routeWidth * ARROW_RATIO} height={routeWidth * ARROW_RATIO * (isFollowing ? arrowStretch(heading, car.heading) : 1)} zIndex={-1}
        />
      )) : null}
      {ready && isFollowing ? (
        <NaverMapMarkerOverlay {...coord(car)} image={require('../../../assets/navigation/car-3d.png')} width={CAR_3D} height={CAR_3D} anchor={MIDDLE} zIndex={1} />
      ) : null}
      {ready ? stops.map((stop) => (
        <NaverMapMarkerOverlay key={`${stop.name}/${stop.lat}/${stop.lng}/${stop.active}`} {...coord(stop)} {...PIN}>
          <Pin key={`${stop.name}/${stop.lat}/${stop.lng}/${stop.active}`} {...stop} />
        </NaverMapMarkerOverlay>
      )) : null}
    </NaverMapView>
  );
}

const styles = StyleSheet.create({
  map: { flex: 1 },
  failure: { flex: 1, justifyContent: 'center', padding: 24 },
});
