import { BackButton, Logo, Screen, color, Text } from '@moata/shared';
import { useFocusEffect } from 'expo-router';
import { useCallback, type ComponentProps, type ReactNode } from 'react';
import { BackHandler, Pressable, ScrollView, StyleSheet, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { SHEET_OVERLAP } from './map-props';
import type { Vehicle } from './ride';

const TAXI: Record<string, string> = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };

function useBack(onBack: () => void) {
  useFocusEffect(
    useCallback(() => {
      const back = BackHandler.addEventListener('hardwareBackPress', () => {
        onBack();
        return true;
      });
      return () => back.remove();
    }, [onBack]),
  );
}

export function Page({ onBack, ...screen }: ComponentProps<typeof Screen> & { onBack: () => void }) {
  useBack(onBack);
  return <Screen {...screen} onBack={onBack} />;
}

export function MapPage({ title, subtitle, map, onBack, children }: { title: string; subtitle: string; map: ReactNode; onBack: () => void; children: ReactNode }) {
  useBack(onBack);
  return (
    <SafeAreaView style={styles.page}>
      <View style={styles.bar}>
        <BackButton onPress={onBack} />
        <Logo />
      </View>
      {map}
      <ScrollView style={styles.sheet} contentContainerStyle={styles.body}>
        <View>
          <Text accessibilityRole="header" style={styles.title}>{title}</Text>
          <Text style={styles.subtitle}>{subtitle}</Text>
        </View>
        {children}
      </ScrollView>
    </SafeAreaView>
  );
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
  page: { flex: 1, backgroundColor: color.white },
  bar: { minHeight: 48, paddingHorizontal: 16, flexDirection: 'row', alignItems: 'center', gap: 8 },
  sheet: { flex: 1, marginTop: -SHEET_OVERLAP, borderTopLeftRadius: SHEET_OVERLAP, borderTopRightRadius: SHEET_OVERLAP, backgroundColor: color.white },
  body: { padding: 20, gap: 20, width: '100%', maxWidth: 480, alignSelf: 'center' },
  title: { fontSize: 22, fontWeight: '800', color: color.ink },
  subtitle: { marginTop: 6, fontSize: 14, lineHeight: 20, color: color.sub },
  fill: { flex: 1, minWidth: 0 },
  vehicle: { padding: 16, borderRadius: 12, backgroundColor: color.field },
  plate: { fontSize: 22, fontWeight: '800', color: color.ink },
  sub: { marginTop: 4, fontSize: 13, color: color.sub },
  line: { flexDirection: 'row', alignItems: 'center', gap: 14 },
  mark: { width: 40, height: 40, borderRadius: 20, alignItems: 'center', justifyContent: 'center', backgroundColor: color.tint },
  markText: { fontSize: 15, fontWeight: '800', color: color.primaryText },
  name: { fontSize: 15, fontWeight: '700', color: color.ink },
  link: { minHeight: 56, flexDirection: 'row', alignItems: 'center', gap: 12 },
  arrow: { fontSize: 24, color: color.sub },
  danger: { minHeight: 44, alignItems: 'center', justifyContent: 'center' },
  dangerText: { fontSize: 14, fontWeight: '700', color: color.bad },
});
