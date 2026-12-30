import { Text } from '@moata/shared';
import type { ReactNode } from 'react';
import { StyleSheet, View } from 'react-native';

import { instructionText, type Maneuver } from './guide';
import { NavigationMap } from './map';
import { OVERVIEW_HEIGHT, type MapProps } from './map-props';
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
        <Text style={styles.instruction}>{searching ? SEARCHING : arrivedAt ? `${arrivedAt}에 도착했어요` : instructionText(maneuver, metersLeft, then)}</Text>
        {!searching && maneuver.type !== 'arrive' && maneuver.name ? <Text style={styles.road}>{maneuver.name}</Text> : null}
      </View>
    </View>
  );
}

export function GuideMap({ wide, children, ...map }: MapProps & { wide: boolean; children: ReactNode }) {
  return (
    <View style={wide ? styles.fill : styles.small}>
      <NavigationMap {...map} />
      {children}
      <Text style={styles.credit}>© OpenStreetMap contributors · 실제 표지판과 신호 우선</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1 },
  small: { height: OVERVIEW_HEIGHT },
  banner: { position: 'absolute', top: 12, left: 12, right: 12, minHeight: 72, paddingHorizontal: 16, paddingVertical: 12, borderRadius: 16, backgroundColor: '#007d70', flexDirection: 'row', alignItems: 'center', gap: 14 },
  symbol: { minWidth: 32, fontSize: 30, fontWeight: '800', color: '#ffffff', textAlign: 'center' },
  instruction: { fontSize: 19, lineHeight: 26, fontWeight: '800', color: '#ffffff' },
  road: { marginTop: 2, fontSize: 14, fontWeight: '600', color: '#d3f3ea' },
  credit: { position: 'absolute', right: 8, bottom: 24, overflow: 'hidden', paddingHorizontal: 6, paddingVertical: 2, borderRadius: 6, backgroundColor: '#ffffffe6', fontSize: 10, color: '#526680' },
});
