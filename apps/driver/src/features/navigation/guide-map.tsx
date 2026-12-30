import { color, gradient, PICTURES, size, Text } from '@moata/shared';
import { useState, type ReactNode } from 'react';
import { Image, Pressable, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { instructionText, type Maneuver } from './guide';
import { NavigationMap } from './map';
import type { MapProps } from './map-props';
import { SEARCHING } from './trip';

const SYMBOLS = { left: '←', right: '→', uturn: '↩\uFE0E' };
const FORKS = { left: '↖\uFE0E', right: '↗\uFE0E', uturn: '↩\uFE0E' };

function symbol({ type, modifier }: Maneuver) {
  if (type === 'arrive') return '●';
  return (type === 'fork' ? FORKS : SYMBOLS)[modifier ?? 'right'];
}

type Next = { maneuver: Maneuver; metersLeft: number; then: Maneuver | null };

export function Banner({ next, searching, arrivedAt }: { next: Next; searching: boolean; arrivedAt: string | null }) {
  const { maneuver, metersLeft, then } = next;
  return (
    <View accessibilityLiveRegion="polite" style={styles.banner}>
      <Text accessible={false} style={styles.symbol}>{searching ? '↻' : symbol(maneuver)}</Text>
      <View style={styles.fill}>
        <Text accessibilityRole="header" maxFontSizeMultiplier={1.4} style={styles.instruction}>{searching ? SEARCHING : arrivedAt ? `${arrivedAt}에 도착했어요` : instructionText(maneuver, metersLeft, then)}</Text>
        {!searching && maneuver.type !== 'arrive' && maneuver.name ? <Text maxFontSizeMultiplier={1.4} style={styles.road}>{maneuver.name}</Text> : null}
      </View>
    </View>
  );
}

export function GuideMap({ onBack, children, ...map }: MapProps & { onBack: () => void; children: ReactNode }) {
  const { top } = useSafeAreaInsets();
  const [height, setHeight] = useState<number>();
  return (
    <View style={styles.map} onLayout={({ nativeEvent }) => setHeight(nativeEvent.layout.height)}>
      <NavigationMap {...map} height={height} />
      <View pointerEvents="box-none" style={[styles.top, { top: top + 8 }]}>
        <Pressable onPress={onBack} accessibilityRole="button" accessibilityLabel="뒤로" style={styles.back}>
          <Image source={PICTURES.back} style={{ width: 10, height: 17 }} />
        </Pressable>
        {children}
      </View>
      <Text maxFontSizeMultiplier={1.3} style={styles.credit}>© OpenStreetMap contributors · 실제 표지판과 신호 우선</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1 },
  map: { flex: 1, minHeight: 280 },
  top: { position: 'absolute', left: 16, right: 16, gap: 8 },
  back: { width: 44, height: 44, borderRadius: 22, alignItems: 'center', justifyContent: 'center', backgroundColor: color.white, boxShadow: `0px 2px 10px ${color.ink}26` },
  banner: { minHeight: 72, paddingHorizontal: 16, paddingVertical: 12, borderRadius: 16, backgroundColor: color.primary, backgroundImage: gradient, flexDirection: 'row', alignItems: 'center', gap: 14 },
  symbol: { minWidth: 32, fontSize: size.large, fontWeight: '800', color: color.white, textAlign: 'center' },
  instruction: { fontSize: size.heading, lineHeight: 26, fontWeight: '800', color: color.white },
  road: { marginTop: 2, fontSize: size.text, fontWeight: '600', color: color.tint },
  credit: { position: 'absolute', right: 8, bottom: 24, overflow: 'hidden', paddingHorizontal: 6, paddingVertical: 2, borderRadius: 6, backgroundColor: color.white, fontSize: size.tiny, color: color.sub },
});
