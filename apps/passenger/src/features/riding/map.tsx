import { addNaverMapAuthFailureListener, NaverMapMarkerOverlay, NaverMapPathOverlay, NaverMapView, type NaverMapViewRef } from '@mj-studio/react-native-naver-map';
import { color, size, Text } from '@moata/shared';
import { useEffect, useMemo, useRef, useState } from 'react';
import { Pressable, StyleSheet, useWindowDimensions, View } from 'react-native';

import { MAP_HEIGHT, overviewCamera, SHEET_OVERLAP, type LatLng, type MapProps } from './map-props';

const PADDING = { bottom: SHEET_OVERLAP };
const MOVE_MS = 300;

const coord = ({ lat, lng }: LatLng) => ({ latitude: lat, longitude: lng });

export function RideMap({ line, pins, car, fit }: MapProps) {
  const map = useRef<NaverMapViewRef>(null);
  const [isListening, setListening] = useState(false);
  const [isReady, setReady] = useState(false);
  const [failure, setFailure] = useState<string>();
  const { width } = useWindowDimensions();
  const coords = useMemo(() => line.map(coord), [line]);
  useEffect(() => {
    const subscription = addNaverMapAuthFailureListener(({ code }) => setFailure(code));
    setListening(true);
    return () => subscription.remove();
  }, []);
  const showAll = (duration: number) => {
    const camera = overviewCamera([...line, ...pins, ...(car ? [car] : [])], width);
    if (camera) map.current?.animateCameraTo({ ...camera, duration });
  };
  const hasFitted = useRef(false);
  useEffect(() => {
    if (!isReady) return;
    showAll(hasFitted.current ? MOVE_MS : 0);
    hasFitted.current = true;
  }, [isReady, fit, width]);

  if (failure)
    return (
      <View style={[styles.box, styles.failure]}>
        <Text maxFontSizeMultiplier={1.5} accessibilityLiveRegion="polite" style={styles.failureText}>지금은 지도를 볼 수 없어요. 아래 내용은 그대로 쓸 수 있어요. ({failure})</Text>
      </View>
    );
  return (
    <View style={styles.box}>
      {isListening ? (
        <NaverMapView
          ref={map} style={styles.map} onInitialized={() => setReady(true)}
          isUseTextureViewAndroid isShowZoomControls={false} isShowLocationButton={false} isShowScaleBar={false} isShowCompass={false}
          isRotateGesturesEnabled={false} isTiltGesturesEnabled={false} mapPadding={PADDING}>
          {coords.length > 1 ? <NaverMapPathOverlay coords={coords} width={7} color={color.primary} outlineWidth={1} outlineColor={color.white} /> : null}
          {pins.map((pin) => {
            const key = `${pin.order}/${pin.name}/${pin.isMine}`;
            return (
              <NaverMapMarkerOverlay key={key} {...coord(pin)} width={150} height={48} anchor={{ x: 0.5, y: 0.87 }}>
                <View key={key} collapsable={false} style={styles.pin}>
                  <View style={[styles.bubble, pin.isMine ? styles.mine : null]}>
                    <Text allowFontScaling={false} numberOfLines={1} style={[styles.name, pin.isMine ? styles.mineText : null]}>{pin.order}  {pin.name}</Text>
                  </View>
                  <View style={styles.dot} />
                </View>
              </NaverMapMarkerOverlay>
            );
          })}
          {car ? <NaverMapMarkerOverlay {...coord(car)} width={40} height={40} anchor={{ x: 0.5, y: 0.5 }} zIndex={1} image={require('../../../assets/riding/taxi-marker.png')} /> : null}
        </NaverMapView>
      ) : null}
      <Pressable onPress={() => showAll(MOVE_MS)} accessibilityRole="button" accessibilityLabel="전체 경로 보기" hitSlop={8} style={({ pressed }) => [styles.all, pressed ? { opacity: 0.7 } : null]}>
        <Text maxFontSizeMultiplier={1.5} style={styles.allText}>전체 경로 보기</Text>
      </Pressable>
      <Text allowFontScaling={false} style={styles.credit}>© OpenStreetMap contributors</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  box: { height: MAP_HEIGHT, backgroundColor: color.canvas },
  map: { flex: 1 },
  failure: { padding: 24, justifyContent: 'center' },
  failureText: { fontSize: 14, lineHeight: 20, textAlign: 'center', color: color.sub },
  pin: { width: 150, height: 48, alignItems: 'center' },
  bubble: { height: 30, maxWidth: 150, paddingHorizontal: 10, borderRadius: 10, borderWidth: 1, borderColor: color.border, backgroundColor: color.white, justifyContent: 'center' },
  mine: { borderColor: color.primary, backgroundColor: color.primary },
  name: { fontSize: size.note, fontWeight: '700', color: color.ink },
  mineText: { color: color.white },
  dot: { marginTop: 4, width: 12, height: 12, borderRadius: 6, borderWidth: 2, borderColor: color.white, backgroundColor: color.primary },
  all: { position: 'absolute', top: 12, right: 12, minHeight: 36, paddingHorizontal: 12, borderRadius: 18, borderWidth: 1, borderColor: color.border, backgroundColor: color.white, justifyContent: 'center' },
  allText: { fontSize: size.note, fontWeight: '700', color: color.ink },
  credit: { position: 'absolute', right: 8, bottom: 24, overflow: 'hidden', paddingHorizontal: 6, paddingVertical: 2, borderRadius: 6, backgroundColor: color.white, fontSize: 10, color: color.sub },
});
