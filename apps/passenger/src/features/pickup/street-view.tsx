import { Button, color, Heading, Note, Rows, size, Text } from '@moata/shared';
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { ActivityIndicator, Platform, Pressable, ScrollView, StyleSheet, View } from 'react-native';
import { WebView } from 'react-native-webview';

import { RideMap } from '../riding/map';
import type { LatLng } from '../riding/map-props';
import { useBack } from '../riding/parts';
import { baseUrlOf, createPhoto, isOwnPage, pageOf } from './street';

const KEY = process.env.EXPO_PUBLIC_NAVER_MAPS_CLIENT_ID ?? '';
const BASE_URL = baseUrlOf(__DEV__, process.env.EXPO_PUBLIC_API_URL);
const CAN_LOAD = Platform.OS !== 'web' && !!KEY && !!BASE_URL;
const HEIGHT = 210;

function BackCloses({ onClose }: { onClose: () => void }) {
  useBack(onClose);
  return null;
}

export type StreetProps = {
  car: LatLng | null;
  me: LatLng | null;
  vehicle: [string, string];
  isBig: boolean;
  canOpen: boolean;
  area: number;
  onBig: (isBig: boolean) => void;
  onY: (y: number) => void;
};

export function StreetView({ car, me, vehicle, isBig, canOpen, area, onBig, onY, isWaiting, answer }: StreetProps & { isWaiting: boolean; answer: string }) {
  const [store] = useState(() => {
    const photo = createPhoto(CAN_LOAD);
    photo.see(car, me);
    return photo;
  });
  const { phase, car: spot, pan, words } = useSyncExternalStore(store.subscribe, store.get, store.get);
  const web = useRef<WebView<object>>(null);
  const source = useMemo(() => ({ html: spot ? pageOf(KEY, spot) : '', baseUrl: BASE_URL }), [spot]);
  useEffect(() => store.see(car, me), [store, car, me]);
  useEffect(() => store.close, [store]);
  useEffect(() => {
    if (phase === 'PHOTO' && pan !== null) web.current?.injectJavaScript(`look(${pan});true;`);
  }, [phase, pan]);
  useEffect(() => {
    if (isBig && phase !== 'PHOTO') onBig(false);
  }, [isBig, phase, onBig]);

  if (phase === 'NO_CAR' || (phase === 'MAP' && !car)) return <Note title="차량 위치를 확인하지 못했어요">새 위치를 받으면 차 주변을 보여 드릴게요.</Note>;
  if (phase === 'MAP')
    return (
      <View style={styles.block}>
        <View pointerEvents="none" style={styles.box}><RideMap line={[]} pins={[]} car={car} fit={0} height={HEIGHT} isPlain /></View>
        <Text style={styles.words}>이곳은 거리 사진이 없어서 지도로 보여 드려요.</Text>
      </View>
    );
  const close = () => onBig(false);
  return (
    <View onLayout={({ nativeEvent: { layout } }) => onY(layout.y)} style={isBig ? [styles.big, { height: area }] : styles.block}>
      <View style={isBig ? styles.hidden : null}>{isWaiting ? <Heading title="기다리는 동안 차 주변을 보세요" /> : null}</View>
      <View style={isBig ? styles.fill : styles.box}>
        <View pointerEvents={isBig ? 'auto' : 'none'} accessible accessibilityRole="image" accessibilityLabel="차 주변 거리 사진" style={styles.fill}>
          <WebView
            ref={web} source={source} originWhitelist={['*']} setSupportMultipleWindows={false} cacheEnabled={false} scrollEnabled={false} overScrollMode="never"
            onMessage={({ nativeEvent }) => store.hear(nativeEvent.data)} onError={store.fail} onRenderProcessGone={store.fail} onContentProcessDidTerminate={store.fail}
            onShouldStartLoadWithRequest={({ url }) => isOwnPage(url, BASE_URL)}
          />
        </View>
        {phase === 'LOADING' ? <View style={styles.cover}><ActivityIndicator color={color.primary} accessibilityLabel="거리 사진을 불러오는 중" /></View> : null}
        {phase === 'PHOTO' && !isBig ? (
          <>
            <Text maxFontSizeMultiplier={1.5} accessible={false} style={[styles.tag, styles.name]}>차 주변 거리 사진</Text>
            {canOpen ? <Pressable onPress={() => onBig(true)} accessibilityRole="button" accessibilityLabel="거리 사진 크게 보기" hitSlop={10} style={({ pressed }) => [styles.open, pressed ? { opacity: 0.7 } : null]}>
              <Text maxFontSizeMultiplier={1.5} style={styles.openText}>크게 보기</Text>
            </Pressable> : null}
          </>
        ) : null}
        {isBig ? <View pointerEvents="none" style={styles.hint}><Text maxFontSizeMultiplier={1.5} style={styles.tag}>밀어서 둘러보기</Text></View> : null}
      </View>
      {isBig ? (
        <ScrollView style={{ flexGrow: 0, maxHeight: area * 0.45 }} contentContainerStyle={styles.panel}>
          <BackCloses onClose={close} />
          {answer ? <Text accessibilityLiveRegion="polite" style={styles.answer}>{answer}</Text> : null}
          <Text style={styles.words}>{words}</Text>
          <Rows items={[vehicle]} />
          <Button title="안내로 돌아가기" onPress={close} />
        </ScrollView>
      ) : words ? <Text style={styles.words}>{words}</Text> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  block: { gap: 12 },
  big: { marginHorizontal: -20, backgroundColor: color.white },
  hidden: { display: 'none' },
  fill: { flex: 1 },
  box: { height: HEIGHT, borderRadius: 16, overflow: 'hidden', backgroundColor: color.canvas },
  cover: { position: 'absolute', top: 0, right: 0, bottom: 0, left: 0, alignItems: 'center', justifyContent: 'center', backgroundColor: color.canvas },
  tag: { overflow: 'hidden', paddingVertical: 5, paddingHorizontal: 10, borderRadius: 8, fontSize: size.note, lineHeight: 18, fontWeight: '700', color: color.white, backgroundColor: color.ink },
  name: { position: 'absolute', top: 12, left: 12 },
  open: { position: 'absolute', top: 12, right: 12, paddingVertical: 5, paddingHorizontal: 10, borderRadius: 8, backgroundColor: color.white },
  openText: { fontSize: size.note, lineHeight: 18, fontWeight: '700', color: color.ink },
  hint: { position: 'absolute', bottom: 40, left: 0, right: 0, alignItems: 'center' },
  panel: { padding: 20, gap: 16 },
  answer: { fontSize: size.item, lineHeight: 24, fontWeight: '700', color: color.ink },
  words: { fontSize: size.note, lineHeight: 18, color: color.sub },
});
