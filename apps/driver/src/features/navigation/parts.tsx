import { color } from '@moata/shared';
import type { ReactNode } from 'react';
import { Image, Pressable, StyleSheet, Text, View, type ImageSourcePropType } from 'react-native';

import { SHEET_OVERLAP } from './map-props';

const GREEN = '#007d70';
const SOFT = '#526680';

const KOREA_MS = 9 * 3600_000;
export const clock = (ms: number) => new Date(ms + KOREA_MS).toISOString().slice(11, 16);

export function TopBar({ title, tool, toolLabel, onBack }: { title: string; tool: ImageSourcePropType; toolLabel: string; onBack: () => void }) {
  return (
    <View style={styles.bar}>
      <Pressable onPress={onBack} accessibilityRole="button" accessibilityLabel="뒤로" hitSlop={14} style={styles.back}>
        <Image source={require('../../../assets/navigation/back.png')} style={{ width: 9, height: 15 }} />
      </Pressable>
      <Image source={require('../../../assets/navigation/symbol.png')} style={{ width: 34, height: 28 }} />
      <Text style={styles.brand}>모아타</Text>
      <View style={styles.barLine} />
      <Text accessibilityRole="header" style={styles.barTitle}>{title}</Text>
      <Pressable disabled accessibilityRole="button" accessibilityLabel={toolLabel} accessibilityState={{ disabled: true }} style={styles.off}>
        <Image source={tool} style={styles.tool} resizeMode="contain" />
      </Pressable>
    </View>
  );
}

const TABS: [string, ImageSourcePropType][] = [
  ['배차', require('../../../assets/navigation/tab-taxi.png')],
  ['승차장', require('../../../assets/navigation/tab-pin.png')],
  ['운행 내역', require('../../../assets/navigation/tab-receipt.png')],
  ['기사 정보', require('../../../assets/navigation/tab-user.png')],
];

export function TabBar() {
  return (
    <View style={styles.tabs}>
      {TABS.map(([name, icon], i) => (
        <Pressable key={name} disabled accessibilityRole="tab" accessibilityLabel={name} accessibilityState={{ disabled: true, selected: i === 0 }} style={styles.tab}>
          <Image source={icon} style={styles.tabIcon} resizeMode="contain" />
          <Text style={[styles.tabText, i === 0 ? { color: GREEN, fontWeight: '700' } : null]}>{name}</Text>
        </Pressable>
      ))}
    </View>
  );
}

export function Heading({ title, subtitle, badge }: { title: string; subtitle: string; badge?: string }) {
  return (
    <View style={styles.heading}>
      <View style={styles.headingRow}>
        <Text accessibilityRole="header" style={styles.title}>{title}</Text>
        {badge ? <Text style={styles.badge}>{badge}</Text> : null}
      </View>
      <Text style={styles.subtitle}>{subtitle}</Text>
    </View>
  );
}

export function Stats({ items }: { items: [string, string][] }) {
  return (
    <View style={styles.stats}>
      {items.map(([name, value], i) => (
        <View key={name} accessible accessibilityLabel={`${name} ${value}`} style={[styles.stat, i ? styles.statLine : null]}>
          <Text style={styles.statName}>{name}</Text>
          <Text style={[styles.statValue, i === items.length - 1 ? { color: GREEN } : null]}>{value}</Text>
        </View>
      ))}
    </View>
  );
}

export function Row({ icon, title, detail, right, strong }: { icon: ImageSourcePropType; title: string; detail: string; right: string; strong?: boolean }) {
  return (
    <View style={styles.row}>
      <Image source={icon} style={{ width: 43, height: 43 }} />
      <View style={styles.rowText}>
        <Text style={styles.rowTitle}>{title}</Text>
        <Text style={styles.rowDetail}>{detail}</Text>
      </View>
      <Text style={[styles.rowRight, strong ? { color: GREEN } : null]}>{right}</Text>
    </View>
  );
}

export function Tip({ icon, title, children }: { icon: ImageSourcePropType; title: string; children?: string }) {
  return (
    <View style={styles.tip}>
      <Image source={icon} style={styles.tipIcon} resizeMode="contain" />
      <View style={styles.rowText}>
        <Text style={styles.tipTitle}>{title}</Text>
        {children ? <Text style={styles.rowDetail}>{children}</Text> : null}
      </View>
    </View>
  );
}

export function StopCard({ passenger, code, name, count }: { passenger: string; code: string; name: string; count: number }) {
  return (
    <View style={styles.card}>
      <Image source={require('../../../assets/navigation/stop-pin.png')} style={{ width: 44, height: 44 }} />
      <View style={styles.rowText}>
        <Text style={styles.cardTitle}>{passenger} · {code}</Text>
        <Text style={styles.cardName}>{name}</Text>
      </View>
      <Text style={styles.cardRight}>{count}명 하차</Text>
    </View>
  );
}

export function OutlineButton({ title, onPress, disabled = false }: { title: string; onPress: () => void; disabled?: boolean }) {
  return (
    <Pressable
      onPress={onPress} disabled={disabled} accessibilityRole="button" accessibilityLabel={title} accessibilityState={{ disabled }}
      style={({ pressed }) => [styles.outline, disabled ? { opacity: 0.45 } : pressed ? { opacity: 0.8 } : null]}>
      <Image source={require('../../../assets/navigation/arrive-pin.png')} style={{ width: 16, height: 19 }} />
      <Text style={styles.outlineText}>{title}</Text>
    </Pressable>
  );
}

export function OffText({ title }: { title: string }) {
  return (
    <Pressable disabled accessibilityRole="button" accessibilityLabel={title} accessibilityState={{ disabled: true }} style={styles.offText}>
      <Text style={styles.danger}>{title}</Text>
    </Pressable>
  );
}

export function Done({ items }: { items: { name: string; passenger: string; at: string }[] }) {
  return (
    <View>
      <View style={styles.doneLine} />
      {items.map(({ name, passenger, at }, i) => (
        <View key={i} style={styles.done}>
          <Image source={require('../../../assets/navigation/check.png')} style={{ width: 34, height: 34 }} />
          <View style={styles.doneText}>
            <Text style={styles.doneName}>{name}</Text>
            <Text style={styles.donePassenger}>{passenger}</Text>
            <Text style={styles.doneAt}>{at} 하차</Text>
          </View>
        </View>
      ))}
    </View>
  );
}

export function Details({ items }: { items: [string, string][] }) {
  return (
    <View style={styles.details}>
      {items.map(([name, value], i) => (
        <View key={name} style={[styles.detail, i ? styles.detailLine : null]}>
          <Text style={styles.detailName}>{name}</Text>
          <Text style={[styles.detailValue, i === items.length - 1 ? { color: GREEN } : null]}>{value}</Text>
        </View>
      ))}
    </View>
  );
}

export function Sheet({ children }: { children: ReactNode }) {
  return <View style={styles.sheet}>{children}</View>;
}

export function Handle({ open, onPress }: { open: boolean; onPress: () => void }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={open ? '지도 크게 보기' : '운행 정보 보기'} hitSlop={10} style={styles.handleArea}>
      <View style={styles.handle} />
    </Pressable>
  );
}

const styles = StyleSheet.create({
  bar: { height: 51, paddingHorizontal: 20, flexDirection: 'row', alignItems: 'center', borderBottomWidth: 1, borderBottomColor: '#e4eaf2', backgroundColor: '#ffffff' },
  back: { width: 25 },
  brand: { marginLeft: 6, fontSize: 22, fontWeight: '900', color: GREEN },
  barLine: { marginHorizontal: 14, width: 1, height: 16, backgroundColor: '#e4eaf2' },
  barTitle: { flex: 1, fontSize: 16, fontWeight: '700', color: color.ink },
  off: { opacity: 0.45 },
  tool: { width: 21, height: 21 },
  tabs: { height: 59, flexDirection: 'row', paddingHorizontal: 7, borderTopWidth: 1, borderTopColor: '#e4eaf2', backgroundColor: '#ffffff' },
  tab: { flex: 1, alignItems: 'center', justifyContent: 'center', gap: 5 },
  tabIcon: { width: 22, height: 22 },
  tabText: { fontSize: 11, fontWeight: '600', color: color.sub },
  heading: { gap: 6 },
  headingRow: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 12 },
  title: { flexShrink: 1, fontSize: 23, lineHeight: 32, fontWeight: '800', color: color.ink },
  badge: { overflow: 'hidden', paddingHorizontal: 17, paddingVertical: 5, borderRadius: 14, fontSize: 13, fontWeight: '700', color: GREEN, backgroundColor: '#e5f7f1' },
  subtitle: { fontSize: 15, lineHeight: 21, fontWeight: '500', color: color.sub },
  stats: { flexDirection: 'row', paddingVertical: 12, borderRadius: 16, backgroundColor: '#f5f7fa' },
  stat: { flex: 1, alignItems: 'center', gap: 6 },
  statLine: { borderLeftWidth: 1, borderLeftColor: '#d8e2ee' },
  statName: { fontSize: 14, fontWeight: '600', color: color.sub },
  statValue: { fontSize: 20, fontWeight: '800', color: color.ink },
  row: { minHeight: 68, flexDirection: 'row', alignItems: 'center', gap: 13 },
  rowText: { flex: 1, gap: 5 },
  rowTitle: { fontSize: 16, fontWeight: '700', color: color.ink },
  rowDetail: { fontSize: 14, fontWeight: '500', color: SOFT },
  rowRight: { fontSize: 15, fontWeight: '700', color: color.ink },
  tip: { flexDirection: 'row', gap: 12, padding: 15, borderRadius: 12, backgroundColor: '#e5f7f1' },
  tipIcon: { width: 18, height: 18 },
  tipTitle: { fontSize: 15, fontWeight: '700', color: GREEN },
  card: { flexDirection: 'row', alignItems: 'center', gap: 13, paddingVertical: 20, paddingHorizontal: 17, borderRadius: 16, backgroundColor: '#e5f7f1' },
  cardTitle: { fontSize: 17, fontWeight: '700', color: color.ink },
  cardName: { fontSize: 15, fontWeight: '700', color: GREEN },
  cardRight: { fontSize: 16, fontWeight: '700', color: GREEN },
  outline: { flex: 2, minHeight: 52, borderWidth: 1.4, borderColor: GREEN, borderRadius: 14, backgroundColor: '#e5f7f1', flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 8 },
  outlineText: { fontSize: 16, fontWeight: '700', color: GREEN },
  offText: { flex: 1, minHeight: 52, alignItems: 'center', justifyContent: 'center', opacity: 0.45 },
  danger: { fontSize: 15, fontWeight: '700', color: color.bad },
  doneLine: { position: 'absolute', left: 18, top: 28, bottom: 28, width: 2, backgroundColor: '#d8e2f0' },
  done: { height: 57, paddingLeft: 2, flexDirection: 'row', alignItems: 'center', gap: 14 },
  doneText: { flex: 1, height: 57, flexDirection: 'row', alignItems: 'center', borderBottomWidth: 1, borderBottomColor: '#e4eaf2' },
  doneName: { flex: 1.2, fontSize: 17, fontWeight: '700', color: SOFT },
  donePassenger: { flex: 0.6, fontSize: 14, fontWeight: '600', color: SOFT },
  doneAt: { flex: 1, fontSize: 15, fontWeight: '700', color: SOFT, textAlign: 'right' },
  details: { paddingHorizontal: 17, borderRadius: 16, backgroundColor: '#f5f7fa' },
  detail: { height: 47, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  detailLine: { borderTopWidth: 1, borderTopColor: '#d8e2f0' },
  detailName: { fontSize: 15, fontWeight: '600', color: SOFT },
  detailValue: { fontSize: 16, fontWeight: '700', color: color.ink },
  sheet: { marginTop: -SHEET_OVERLAP, borderTopLeftRadius: 24, borderTopRightRadius: 24, backgroundColor: '#ffffff' },
  handleArea: { height: 22, alignItems: 'center', justifyContent: 'center' },
  handle: { width: 38, height: 4, borderRadius: 4, backgroundColor: '#d9e1ed' },
});
