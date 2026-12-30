import { addNaverMapAuthFailureListener, NaverMapMarkerOverlay, NaverMapPathOverlay, NaverMapView } from '@mj-studio/react-native-naver-map';
import { color, Failure, size, Text } from '@moata/shared';
import { useEffect, useMemo, useState } from 'react';
import { StyleSheet, useWindowDimensions, View } from 'react-native';

import type { LatLng } from './guide';
import { overviewCamera, SHEET_OVERLAP, type MapProps } from './map-props';

const REASONS: Record<string, string> = {
  800: '앱에 지도 키가 없어요. apps/driver/.env.local에 NAVER_MAPS_CLIENT_ID를 적고, apps/driver에서 npx expo prebuild --clean을 실행한 뒤 앱을 다시 빌드해 주세요.',
  401: '지도 키가 틀렸거나 네이버 콘솔에 앱 ID(com.moata.driver)가 등록되지 않았어요.',
  429: '네이버 콘솔에서 Dynamic Map이 꺼져 있거나 사용량을 넘었어요.',
};

const PADDING = { bottom: SHEET_OVERLAP };

const coord = ({ lat, lng }: LatLng) => ({ latitude: lat, longitude: lng });

export function NavigationMap({ line, stops, car, follow, moveMs, height }: MapProps) {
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
  const coords = useMemo(() => line.map(coord), [line]);
  const { width } = useWindowDimensions();
  const overview = useMemo(() => overviewCamera([...line, ...stops], width, height), [line, stops, width, height]);
  if (error) return <View style={styles.failure}><Failure>{error}</Failure></View>;
  if (!listening) return null;
  return (
    <NaverMapView
      style={styles.map}
      camera={follow && car ? { ...coord(car), zoom: 16.5, bearing: car.heading, tilt: 0 } : overview}
      animationDuration={follow && car ? moveMs : 300} animationEasing={follow && car ? 'Linear' : 'EaseOut'}
      isUseTextureViewAndroid isShowZoomControls={false} isShowLocationButton={false} isShowScaleBar={false} mapPadding={PADDING}
      locationOverlay={car ? {
        isVisible: true, position: coord(car), bearing: car.heading, circleRadius: 0,
        image: require('../../../assets/navigation/car.png'), imageWidth: 56, imageHeight: 56,
      } : { isVisible: false }}>
      {coords.length > 1 ? <NaverMapPathOverlay coords={coords} width={10} color={color.primary} outlineWidth={2} outlineColor={color.white} /> : null}
      {stops.map((stop) => (
        <NaverMapMarkerOverlay key={`${stop.name}/${stop.active}`} {...coord(stop)} width={190} height={48} anchor={{ x: 0.5, y: 0.87 }}>
          <View key={`${stop.name}/${stop.active}`} collapsable={false} style={styles.stop}>
            <View style={[styles.bubble, stop.active ? styles.activeBubble : null]}>
              {stop.order ? <Text maxFontSizeMultiplier={1} style={[styles.order, stop.active ? styles.activeOrder : null]}>{stop.order}</Text> : null}
              <Text maxFontSizeMultiplier={1} numberOfLines={1} style={[styles.name, stop.active ? styles.activeName : null]}>{stop.name}</Text>
            </View>
            <View style={[styles.dot, stop.active ? styles.activeDot : null]} />
          </View>
        </NaverMapMarkerOverlay>
      ))}
    </NaverMapView>
  );
}

const styles = StyleSheet.create({
  map: { flex: 1 },
  failure: { flex: 1, justifyContent: 'center', padding: 24 },
  stop: { width: 190, height: 48, alignItems: 'center' },
  bubble: { height: 30, paddingHorizontal: 10, borderRadius: 9, borderWidth: 1, borderColor: color.primarySoft, backgroundColor: color.white, flexDirection: 'row', alignItems: 'center', gap: 7 },
  activeBubble: { borderColor: color.primary, backgroundColor: color.primary },
  order: { fontSize: size.item, fontWeight: '800', color: color.primaryText },
  activeOrder: { color: color.white },
  name: { flexShrink: 1, fontSize: size.item, fontWeight: '800', color: color.ink },
  activeName: { color: color.white },
  dot: { marginTop: 3, width: 14, height: 14, borderRadius: 7, borderWidth: 3, borderColor: color.primary, backgroundColor: color.white },
  activeDot: { borderColor: color.white, backgroundColor: color.primary },
});
