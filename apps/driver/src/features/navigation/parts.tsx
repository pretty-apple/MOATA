import { BackButton, Badge, color, Logo, size, Text } from '@moata/shared';
import type { ReactNode } from 'react';
import { Pressable, ScrollView, StyleSheet, View } from 'react-native';

import { SHEET_OVERLAP } from './map-props';

const KOREA_MS = 9 * 3600_000;
export const clock = (ms: number) => new Date(ms + KOREA_MS).toISOString().slice(11, 16);

export function TopBar({ title, onBack }: { title: string; onBack: () => void }) {
  return (
    <View style={styles.bar}>
      <BackButton onPress={onBack} />
      <View style={styles.fill}><Logo /></View>
      <Badge text={title} />
    </View>
  );
}

export function Heading({ title, subtitle, label }: { title: string; subtitle: string; label?: string }) {
  return (
    <View style={styles.heading}>
      {label ? <Text style={styles.label}>{label}</Text> : null}
      <Text accessibilityRole="header" style={styles.title}>{title}</Text>
      <Text style={styles.subtitle}>{subtitle}</Text>
    </View>
  );
}

export function Stats({ items }: { items: [string, string][] }) {
  return (
    <View style={styles.stats}>
      {items.map(([name, value], i) => (
        <View key={name} accessible accessibilityLabel={`${name} ${value}`} style={styles.stat}>
          <Text style={styles.statName}>{name}</Text>
          <Text maxFontSizeMultiplier={1.3} style={[styles.statValue, i === items.length - 1 ? { color: color.primaryText } : null]}>{value}</Text>
        </View>
      ))}
    </View>
  );
}

export function Distance({ text }: { text: string }) {
  const [, value, unit] = /^([\d.]+)(\D+)$/.exec(text) ?? ['', text, ''];
  return (
    <Text maxFontSizeMultiplier={1.2} accessibilityLabel={`남은 거리 ${text}`} style={styles.distance}>{value}<Text maxFontSizeMultiplier={1.2} style={styles.unit}> {unit}</Text></Text>
  );
}

export function StopCard({ passenger, code, name, count, order }: { passenger: string; code: string; name: string; count: number; order: number }) {
  return (
    <View style={styles.card}>
      <View style={styles.order}><Text maxFontSizeMultiplier={1.3} style={styles.orderText}>{order}</Text></View>
      <View style={[styles.fill, { gap: 3 }]}>
        <Text style={styles.cardTitle}>{passenger} · {code}</Text>
        <Text style={styles.cardName}>{name}</Text>
      </View>
      <Text style={styles.cardRight}>{count}명 하차</Text>
    </View>
  );
}

export function Progress({ value }: { value: number }) {
  return <View style={styles.track}><View style={[styles.done, { width: `${value * 100}%` }]} /></View>;
}

export function Sheet({ guiding, wide, onWide, children, footer }: { guiding: boolean; wide: boolean; onWide: (wide: boolean) => void; children: ReactNode; footer: ReactNode }) {
  return (
    <View style={styles.sheet}>
      {guiding ? (
        <Pressable onPress={() => onWide(!wide)} accessibilityRole="button" accessibilityLabel={wide ? '운행 정보 보기' : '지도 크게 보기'} hitSlop={10} style={styles.handleArea}>
          <View style={styles.handle} />
        </Pressable>
      ) : <View style={styles.gap} />}
      <ScrollView style={styles.scroll} contentContainerStyle={styles.body}>{children}</ScrollView>
      <View style={styles.footer}>{footer}</View>
    </View>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1, minWidth: 0 },
  bar: { minHeight: 48, paddingHorizontal: 16, flexDirection: 'row', alignItems: 'center', gap: 8, backgroundColor: color.white },
  heading: { gap: 5 },
  label: { fontSize: size.body, fontWeight: '800', color: color.primaryText },
  title: { fontSize: size.title, lineHeight: 30, fontWeight: '800', letterSpacing: -0.4, color: color.ink },
  subtitle: { fontSize: size.item, lineHeight: 21, color: color.sub },
  stats: { flexDirection: 'row', gap: 12 },
  stat: { flex: 1, gap: 4 },
  statName: { fontSize: size.text, fontWeight: '500', color: color.sub },
  statValue: { fontSize: size.title, fontWeight: '800', color: color.ink },
  distance: { fontSize: size.giant, lineHeight: 82, fontWeight: '800', letterSpacing: -2, color: color.primary },
  unit: { fontSize: size.large, letterSpacing: 0 },
  card: { marginHorizontal: -8, padding: 8, flexDirection: 'row', alignItems: 'center', gap: 13, borderRadius: 14, backgroundColor: color.tintStrong },
  order: { width: 46, height: 46, borderRadius: 14, alignItems: 'center', justifyContent: 'center', backgroundColor: color.primary },
  orderText: { fontSize: size.heading, fontWeight: '800', color: color.white },
  cardTitle: { fontSize: size.heading, fontWeight: '700', color: color.ink },
  cardName: { fontSize: size.text, fontWeight: '500', color: color.sub },
  cardRight: { fontSize: size.heading, fontWeight: '800', color: color.primaryText },
  track: { height: 8, borderRadius: 4, overflow: 'hidden', backgroundColor: color.tint },
  done: { height: 8, borderRadius: 4, backgroundColor: color.primary },
  sheet: { flexShrink: 1, marginTop: -SHEET_OVERLAP, borderTopLeftRadius: 24, borderTopRightRadius: 24, backgroundColor: color.white },
  scroll: { flexGrow: 0, flexShrink: 1 },
  body: { paddingHorizontal: 20, paddingBottom: 12, gap: 14 },
  footer: { paddingHorizontal: 16, paddingBottom: 12, gap: 8 },
  gap: { height: SHEET_OVERLAP },
  handleArea: { height: 26, alignItems: 'center', justifyContent: 'center' },
  handle: { width: 33, height: 4, borderRadius: 2, backgroundColor: color.border },
});
