import { addNaverMapAuthFailureListener, NaverMapMarkerOverlay, NaverMapPathOverlay, NaverMapView, type NaverMapViewRef } from '@mj-studio/react-native-naver-map';
import { color, Icon, size, Text } from '@moata/shared';
import { useEffect, useMemo, useRef, useState } from 'react';
import { Linking, Pressable, StyleSheet, useWindowDimensions, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { BAR_HEIGHT, overviewCamera, SHEET_OVERLAP, type LatLng, type MapProps, type PinMapProps } from './map-props';

const MOVE_MS = 300;
const PIN_ZOOM = 16.5;
const CREDIT_MS = 5000;
const CREDIT_URL = 'https://www.openstreetmap.org/copyright';

const coord = ({ lat, lng }: LatLng) => ({ latitude: lat, longitude: lng });

function usePadding() {
  const { top } = useSafeAreaInsets();
  return useMemo(() => ({ top: top + BAR_HEIGHT, bottom: SHEET_OVERLAP }), [top]);
}

function useAuthFailure() {
  const [isListening, setListening] = useState(false);
  const [failure, setFailure] = useState<string>();
  useEffect(() => {
    let subscription: ReturnType<typeof addNaverMapAuthFailureListener> | undefined;
    try {
      subscription = addNaverMapAuthFailureListener(({ code }) => setFailure(code));
    } catch (e) {
      console.warn(e);
    }
    setListening(true);
    return () => subscription?.remove();
  }, []);
  return { isListening, failure };
}

function Unavailable({ code }: { code: string }) {
  return (
    <View style={[styles.box, styles.failure]}>
      <Text maxFontSizeMultiplier={1.5} accessibilityLiveRegion="polite" style={styles.failureText}>지금은 지도를 볼 수 없어요. 아래 내용은 그대로 쓸 수 있어요. ({code})</Text>
    </View>
  );
}

function Credit({ isReady }: { isReady: boolean }) {
  const [isOpen, setOpen] = useState(true);
  useEffect(() => {
    if (!isReady || !isOpen) return;
    const timer = setTimeout(() => setOpen(false), CREDIT_MS);
    return () => clearTimeout(timer);
  }, [isReady, isOpen]);
  return isOpen ? (
    <Pressable onPress={() => void Linking.openURL(CREDIT_URL).catch(() => {})} accessibilityRole="link" accessibilityLabel="© OpenStreetMap contributors" hitSlop={12} style={styles.credit}>
      <Text allowFontScaling={false} style={styles.creditText}>© OpenStreetMap contributors</Text>
    </Pressable>
  ) : (
    <Pressable onPress={() => setOpen(true)} accessibilityRole="button" accessibilityLabel="지도 출처 보기" hitSlop={12} style={[styles.credit, styles.creditIcon]}>
      <Icon name="info" size={16} tint={color.sub} />
    </Pressable>
  );
}

export function PinMap({ center, onLift, onMove }: PinMapProps) {
  const map = useRef<NaverMapViewRef>(null);
  const [first] = useState(center);
  const { isListening, failure } = useAuthFailure();
  const isDragged = useRef(false);
  const padding = usePadding();
  useEffect(() => {
    if (center === first) return;
    isDragged.current = false;
    map.current?.animateCameraTo({ ...coord(center), zoom: PIN_ZOOM, duration: MOVE_MS });
  }, [center, first]);
  if (failure) return <Unavailable code={failure} />;
  return (
    <View style={styles.box}>
      {isListening ? (
        <NaverMapView
          ref={map} style={styles.map} initialCamera={{ ...coord(first), zoom: PIN_ZOOM }} isUseTextureViewAndroid isShowZoomControls={false} isShowLocationButton={false} isShowScaleBar={false} isShowCompass={false}
          isRotateGesturesEnabled={false} isTiltGesturesEnabled={false} mapPadding={padding}
          onCameraChanged={({ reason }) => {
            if (reason !== 'Gesture' || isDragged.current) return;
            isDragged.current = true;
            onLift();
          }}
          onCameraIdle={({ latitude, longitude }) => {
            if (!isDragged.current) return;
            isDragged.current = false;
            onMove({ lat: latitude, lng: longitude });
          }}
        />
      ) : null}
      <View pointerEvents="none" style={[styles.target, padding]}>
        <View style={styles.stick}><Icon name="pin" size={40} /></View>
        <View style={styles.dot} />
      </View>
    </View>
  );
}

export function RideMap({ line, trail = [], pins, car, fit, height }: MapProps) {
  const map = useRef<NaverMapViewRef>(null);
  const { isListening, failure } = useAuthFailure();
  const [isReady, setReady] = useState(false);
  const padding = usePadding();
  const { width } = useWindowDimensions();
  const coords = useMemo(() => line.map(coord), [line]);
  const showAll = (duration: number) => {
    const camera = overviewCamera([...line, ...pins, ...(car ? [car] : [])], width, height - padding.top);
    if (camera) map.current?.animateCameraTo({ ...camera, duration });
  };
  const hasFitted = useRef(false);
  useEffect(() => {
    if (!isReady) return;
    showAll(hasFitted.current ? MOVE_MS : 0);
    hasFitted.current = true;
  }, [isReady, fit, width, height]);

  if (failure) return <Unavailable code={failure} />;
  return (
    <View style={styles.box}>
      {isListening ? (
        <NaverMapView
          ref={map} style={styles.map} onInitialized={() => setReady(true)}
          isUseTextureViewAndroid isShowZoomControls={false} isShowLocationButton={false} isShowScaleBar={false} isShowCompass={false}
          isRotateGesturesEnabled={false} isTiltGesturesEnabled={false} mapPadding={padding}>
          {trail.map((part, i) => (part.length > 1 ? <NaverMapPathOverlay key={i} coords={part.map(coord)} width={7} color={color.faint} outlineWidth={1} outlineColor={color.white} /> : null))}
          {coords.length > 1 ? <NaverMapPathOverlay coords={coords} width={7} color={color.primary} outlineWidth={1} outlineColor={color.white} /> : null}
          {pins.map((pin) => {
            const key = `${pin.order}/${pin.name}/${pin.isMine}`;
            return (
              <NaverMapMarkerOverlay key={key} {...coord(pin)} width={150} height={48} anchor={{ x: 0.5, y: 0.87 }}>
                <View key={key} collapsable={false} style={styles.pin}>
                  <View style={[styles.bubble, pin.isMine ? styles.mine : null]}>
                    <Text allowFontScaling={false} numberOfLines={1} style={[styles.name, pin.isMine ? styles.mineText : null]}>{pin.order}  {pin.name}</Text>
                  </View>
                  <View style={[styles.dot, styles.below]} />
                </View>
              </NaverMapMarkerOverlay>
            );
          })}
          {car ? <NaverMapMarkerOverlay {...coord(car)} width={40} height={40} anchor={{ x: 0.5, y: 0.5 }} zIndex={1} image={require('../../../assets/riding/taxi-marker.png')} /> : null}
        </NaverMapView>
      ) : null}
      <Pressable onPress={() => showAll(MOVE_MS)} accessibilityRole="button" accessibilityLabel="전체 경로 보기" hitSlop={8} style={({ pressed }) => [styles.all, { top: padding.top - 42 }, pressed ? { opacity: 0.7 } : null]}>
        <Text maxFontSizeMultiplier={1.5} style={styles.allText}>전체 경로 보기</Text>
      </Pressable>
      <Credit isReady={isReady} />
    </View>
  );
}

const styles = StyleSheet.create({
  box: { height: '100%', overflow: 'hidden', backgroundColor: color.canvas },
  map: { flex: 1 },
  failure: { paddingTop: 100, paddingHorizontal: 24, paddingBottom: 24, justifyContent: 'center' },
  failureText: { fontSize: 14, lineHeight: 20, textAlign: 'center', color: color.sub },
  pin: { width: 150, height: 48, alignItems: 'center' },
  bubble: { height: 30, maxWidth: 150, paddingHorizontal: 10, borderRadius: 10, borderWidth: 1, borderColor: color.border, backgroundColor: color.white, justifyContent: 'center' },
  mine: { borderColor: color.primary, backgroundColor: color.primary },
  name: { fontSize: size.note, fontWeight: '700', color: color.ink },
  mineText: { color: color.white },
  dot: { width: 12, height: 12, borderRadius: 6, borderWidth: 2, borderColor: color.white, backgroundColor: color.primary },
  below: { marginTop: 4 },
  target: { position: 'absolute', right: 0, left: 0, alignItems: 'center', justifyContent: 'center' },
  stick: { position: 'absolute', bottom: '50%', marginBottom: 4 },
  all: { position: 'absolute', right: 16, minHeight: 36, paddingHorizontal: 12, borderRadius: 18, borderWidth: 1, borderColor: color.border, backgroundColor: color.white, justifyContent: 'center' },
  allText: { fontSize: size.note, fontWeight: '700', color: color.ink },
  credit: { position: 'absolute', right: 8, bottom: 24, overflow: 'hidden', paddingHorizontal: 6, paddingVertical: 2, borderRadius: 6, backgroundColor: color.white },
  creditText: { fontSize: 10, color: color.sub },
  creditIcon: { paddingHorizontal: 2, borderRadius: 10 },
});
