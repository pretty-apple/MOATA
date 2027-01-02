import { addNaverMapAuthFailureListener, NaverMapMarkerOverlay, NaverMapPathOverlay, NaverMapView, type NaverMapViewRef } from '@mj-studio/react-native-naver-map';
import { color, Failure } from '@moata/shared';
import { useEffect, useMemo, useRef, useState } from 'react';
import { PixelRatio, Platform, StyleSheet, useWindowDimensions, View } from 'react-native';

import type { LatLng } from './guide';
import { CAR, CAR_3D, CENTER_ZOOM, FOLLOW, followPadding, overviewCamera, ROUTE, SHEET_OVERLAP, type MapProps } from './map-props';
import { Pin, PIN } from './pin';

const REASONS: Record<string, string> = {
  800: '앱에 지도 키가 없어요. apps/driver/.env.local에 NAVER_MAPS_CLIENT_ID를 적고, apps/driver에서 npx expo prebuild --clean을 실행한 뒤 앱을 다시 빌드해 주세요.',
  401: '지도 키가 틀렸거나 네이버 콘솔에 앱 ID(com.moata.driver)가 등록되지 않았어요.',
  429: '네이버 콘솔에서 Dynamic Map이 꺼져 있거나 사용량을 넘었어요.',
};

const PADDING = { bottom: SHEET_OVERLAP };
const MIDDLE = { x: 0.5, y: 0.5 };
// 안드로이드는 무늬 간격을 실제 픽셀로 받는다
const ARROW_GAP = Platform.OS === 'android' ? PixelRatio.getPixelSizeForLayoutSize(ROUTE.arrowGap) : ROUTE.arrowGap;

const coord = ({ lat, lng }: LatLng) => ({ latitude: lat, longitude: lng });

export function NavigationMap({ line, stops, car, follow, moveMs, height, focus, center }: MapProps) {
  const [listening, setListening] = useState(false);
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
  // 무늬는 첫 좌표부터 놓인다. 차가 나아가도 세모가 길 위에 머물도록 목적지부터 그리고, 세모 그림은 거꾸로 둔다
  const coords = useMemo(() => line.map(coord).reverse(), [line]);
  const { width } = useWindowDimensions();
  const overview = useMemo(() => overviewCamera(focus ?? [...line, ...stops], width, height), [line, stops, focus, width, height]);
  // 고른 자리가 있으면 시트 높이가 바뀌어도 전체 보기로 돌아가지 않는다
  const still = useMemo(() => (center ? { ...coord(center), zoom: CENTER_ZOOM, bearing: 0, tilt: 0 } : overview), [center, overview]);
  const isFollowing = follow && !!car;
  const padding = useMemo(() => (isFollowing ? { ...PADDING, top: followPadding(height) } : PADDING), [isFollowing, height]);
  const map = useRef<NaverMapViewRef>(null);
  useEffect(() => {
    if (center) map.current?.animateCameraTo({ ...coord(center), zoom: CENTER_ZOOM, duration: 300 });
  }, [center]);
  if (error) return <View style={styles.failure}><Failure>{error}</Failure></View>;
  if (!listening) return null;
  return (
    <NaverMapView
      ref={map}
      style={styles.map}
      camera={isFollowing ? { ...coord(car), ...FOLLOW, bearing: car.heading } : still}
      animationDuration={isFollowing ? moveMs : 300} animationEasing={isFollowing ? 'Linear' : 'EaseOut'}
      isUseTextureViewAndroid isShowZoomControls={false} isShowLocationButton={false} isShowScaleBar={false} mapPadding={padding}
      locationOverlay={car && !isFollowing ? {
        isVisible: true, position: coord(car), bearing: car.heading, circleRadius: 0,
        image: require('../../../assets/navigation/car.png'), imageWidth: CAR, imageHeight: CAR,
      } : { isVisible: false }}>
      {coords.length > 1 ? (
        <NaverMapPathOverlay
          coords={coords} width={isFollowing ? ROUTE.guiding : ROUTE.overview} color={color.primary} outlineWidth={ROUTE.outline} outlineColor={ROUTE.outlineColor}
          patternImage={require('../../../assets/navigation/route-arrow.png')} patternInterval={ARROW_GAP}
        />
      ) : null}
      {isFollowing ? (
        <NaverMapMarkerOverlay {...coord(car)} image={require('../../../assets/navigation/car-3d.png')} width={CAR_3D} height={CAR_3D} anchor={MIDDLE} zIndex={1} />
      ) : null}
      {stops.map((stop) => (
        <NaverMapMarkerOverlay key={`${stop.name}/${stop.lat}/${stop.lng}/${stop.active}`} {...coord(stop)} {...PIN}>
          <Pin key={`${stop.name}/${stop.lat}/${stop.lng}/${stop.active}`} {...stop} />
        </NaverMapMarkerOverlay>
      ))}
    </NaverMapView>
  );
}

const styles = StyleSheet.create({
  map: { flex: 1 },
  failure: { flex: 1, justifyContent: 'center', padding: 24 },
});
