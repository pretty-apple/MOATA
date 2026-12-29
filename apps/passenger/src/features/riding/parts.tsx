import { Screen, color } from '@moata/shared';
import { useFocusEffect } from 'expo-router';
import { useCallback, type ComponentProps, type ReactNode } from 'react';
import { BackHandler, Pressable, StyleSheet, Text, View } from 'react-native';

import type { Vehicle } from './ride';

const TAXI: Record<string, string> = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };

export function Page({ onBack, ...screen }: ComponentProps<typeof Screen> & { onBack: () => void }) {
  useFocusEffect(
    useCallback(() => {
      const back = BackHandler.addEventListener('hardwareBackPress', () => {
        onBack();
        return true;
      });
      return () => back.remove();
    }, [onBack]),
  );
  return <Screen {...screen} onBack={onBack} />;
}

export function VehicleCard({ vehicle }: { vehicle: Vehicle }) {
  return (
    <View style={styles.vehicle}>
      <Text style={styles.plate}>{vehicle.plate_number}</Text>
      <Text style={styles.sub}>{[[vehicle.color, vehicle.model].filter(Boolean).join(' '), TAXI[vehicle.taxi_type ?? '']].filter(Boolean).join(' · ')}</Text>
    </View>
  );
}

export function Line({ mark, title, sub, right }: { mark: string; title: string; sub: string; right?: ReactNode }) {
  return (
    <View style={styles.line}>
      <View style={styles.mark}><Text style={styles.markText}>{mark}</Text></View>
      <View style={styles.fill}>
        <Text style={styles.name}>{title}</Text>
        {sub ? <Text style={styles.sub}>{sub}</Text> : null}
      </View>
      {right}
    </View>
  );
}

export function Badge({ text, isOn }: { text: string; isOn: boolean }) {
  return <Text style={[styles.badge, isOn ? styles.badgeOn : null]}>{text}</Text>;
}

export function LinkRow({ title, sub, onPress }: { title: string; sub: string; onPress: () => void }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={title} style={({ pressed }) => [styles.link, pressed ? { opacity: 0.6 } : null]}>
      <View style={styles.fill}>
        <Text style={styles.name}>{title}</Text>
        <Text style={styles.sub}>{sub}</Text>
      </View>
      <Text style={styles.arrow}>›</Text>
    </Pressable>
  );
}

export function DangerLink({ title, onPress }: { title: string; onPress: () => void }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={title} style={styles.danger}>
      <Text style={styles.dangerText}>{title}</Text>
    </Pressable>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1, minWidth: 0 },
  vehicle: { padding: 16, borderRadius: 12, backgroundColor: '#f6f8fc' },
  plate: { fontSize: 22, fontWeight: '800', color: color.ink },
  sub: { marginTop: 4, fontSize: 13, color: color.sub },
  line: { flexDirection: 'row', alignItems: 'center', gap: 14 },
  mark: { width: 40, height: 40, borderRadius: 20, alignItems: 'center', justifyContent: 'center', backgroundColor: '#edf4ff' },
  markText: { fontSize: 15, fontWeight: '800', color: '#205ff5' },
  name: { fontSize: 15, fontWeight: '700', color: color.ink },
  badge: { paddingVertical: 5, paddingHorizontal: 12, borderRadius: 8, overflow: 'hidden', fontSize: 12, fontWeight: '700', color: color.sub, backgroundColor: '#f6f8fc' },
  badgeOn: { color: '#205ff5', backgroundColor: '#edf4ff' },
  link: { minHeight: 56, flexDirection: 'row', alignItems: 'center', gap: 12 },
  arrow: { fontSize: 24, color: color.sub },
  danger: { minHeight: 44, alignItems: 'center', justifyContent: 'center' },
  dangerText: { fontSize: 14, fontWeight: '700', color: color.bad },
});
