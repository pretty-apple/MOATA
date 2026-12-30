import { BackButton, Icon, Logo, Plate, Screen, color, size, Text } from '@moata/shared';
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
  return <Plate number={vehicle.plate_number} about={[[vehicle.color, vehicle.model].filter(Boolean).join(' '), TAXI[vehicle.taxi_type ?? '']].filter(Boolean).join(' · ')} />;
}

export function DangerLink({ title, onPress }: { title: string; onPress: () => void }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={title} style={styles.danger}>
      <Icon name="siren" tint={color.bad} />
      <Text style={styles.dangerText}>{title}</Text>
    </Pressable>
  );
}

const styles = StyleSheet.create({
  page: { flex: 1, backgroundColor: color.white },
  bar: { minHeight: 48, paddingHorizontal: 16, flexDirection: 'row', alignItems: 'center', gap: 8 },
  sheet: { flex: 1, marginTop: -SHEET_OVERLAP, borderTopLeftRadius: SHEET_OVERLAP, borderTopRightRadius: SHEET_OVERLAP, backgroundColor: color.white },
  body: { padding: 20, gap: 20, width: '100%', maxWidth: 480, alignSelf: 'center' },
  title: { fontSize: size.title, fontWeight: '800', letterSpacing: -0.4, color: color.ink },
  subtitle: { marginTop: 6, fontSize: size.text, lineHeight: 20, color: color.sub },
  danger: { minHeight: 44, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 8 },
  dangerText: { fontSize: size.item, fontWeight: '700', color: color.bad },
});
