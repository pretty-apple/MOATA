import { addNaverMapAuthFailureListener, NaverMapMarkerOverlay, NaverMapPathOverlay, NaverMapView } from '@mj-studio/react-native-naver-map';
import { color, Failure } from '@moata/shared';
import { useEffect, useMemo, useState } from 'react';
import { Image, StyleSheet, Text, View } from 'react-native';

import type { LatLng } from './guide';
import type { MapProps } from './map-props';

const REASONS: Record<string, string> = {
  800: '앱에 지도 키가 없어요. apps/driver/.env.local에 NAVER_MAPS_CLIENT_ID를 적고, apps/driver에서 npx expo prebuild --clean을 실행한 뒤 앱을 다시 빌드해 주세요.',
  401: '지도 키가 틀렸거나 네이버 콘솔에 앱 ID(com.moata.driver)가 등록되지 않았어요.',
  429: '네이버 콘솔에서 Dynamic Map이 꺼져 있거나 사용량을 넘었어요.',
};

const PADDING = { bottom: 18 };

const coord = ({ lat, lng }: LatLng) => ({ latitude: lat, longitude: lng });

function around(points: LatLng[]) {
  const lats = points.map((p) => p.lat);
  const lngs = points.map((p) => p.lng);
  const [south, north, west, east] = [Math.min(...lats), Math.max(...lats), Math.min(...lngs), Math.max(...lngs)];
  const [tall, wide] = [(north - south) * 1.95 + 0.002, (east - west) * 1.95 + 0.002];
  return { latitude: (south + north) / 2 - tall * 0.4, longitude: (west + east - wide) / 2, latitudeDelta: tall, longitudeDelta: wide };
}

export function NavigationMap({ line, stops, car, follow, moveMs }: MapProps) {
  const [listening, setListening] = useState(false);
  const [error, setError] = useState<string>();
  useEffect(() => {
    const subscription = addNaverMapAuthFailureListener(({ code, message }) =>
      setError(`${REASONS[code] ?? message} (${code})`));
    setListening(true);
    return () => subscription.remove();
  }, []);
  const coords = useMemo(() => line.map(coord), [line]);
  const region = useMemo(() => around([...line, ...stops]), [line, stops]);
  if (error) return <View style={styles.failure}><Failure>{error}</Failure></View>;
  if (!listening) return null;
  return (
    <NaverMapView
      style={styles.map}
      {...(follow ? { camera: { ...coord(car), zoom: 16.5, bearing: car.heading, tilt: 0 } } : { region })}
      animationDuration={follow ? moveMs : 300} animationEasing={follow ? 'Linear' : 'EaseOut'}
      isShowZoomControls={false} isShowLocationButton={false} isShowScaleBar={false} mapPadding={PADDING}
      locationOverlay={{
        isVisible: true, position: coord(car), bearing: car.heading, circleRadius: 0,
        image: require('../../../assets/navigation/car.png'), imageWidth: 40, imageHeight: 40,
      }}>
      <NaverMapPathOverlay coords={coords} width={7} color="#007d70" outlineWidth={1} outlineColor="#ffffff" />
      {stops.map((stop) => (
        <NaverMapMarkerOverlay key={`${stop.name}/${stop.active}`} {...coord(stop)} width={130} height={48} anchor={{ x: 0.5, y: 0.87 }}>
          <View key={`${stop.name}/${stop.active}`} collapsable={false} style={styles.stop}>
            <View style={[styles.bubble, stop.active ? styles.activeBubble : null]}>
              {stop.order ? <Text style={[styles.order, stop.active ? styles.activeOrder : null]}>{stop.order}</Text> : null}
              <Text style={[styles.name, stop.active ? styles.activeName : null]}>{stop.name}</Text>
            </View>
            <Image source={require('../../../assets/navigation/dot.png')} style={styles.dot} />
          </View>
        </NaverMapMarkerOverlay>
      ))}
    </NaverMapView>
  );
}

const styles = StyleSheet.create({
  map: { flex: 1 },
  failure: { flex: 1, justifyContent: 'center', padding: 24 },
  stop: { width: 130, height: 48, alignItems: 'center' },
  bubble: { height: 30, paddingHorizontal: 10, borderRadius: 10, borderWidth: 1, borderColor: '#d5dfea', backgroundColor: '#ffffff', flexDirection: 'row', alignItems: 'center', gap: 7 },
  activeBubble: { borderColor: '#007d70', backgroundColor: '#007d70' },
  order: { fontSize: 13, fontWeight: '800', color: '#007d70' },
  activeOrder: { color: '#55f0c8' },
  name: { fontSize: 13, fontWeight: '700', color: color.ink },
  activeName: { color: '#ffffff' },
  dot: { marginTop: 4, width: 12, height: 12 },
});
