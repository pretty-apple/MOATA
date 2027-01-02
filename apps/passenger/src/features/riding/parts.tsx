import { BackButton, Icon, Logo, Plate, Screen, color, size, Text } from '@moata/shared';
import { useFocusEffect } from 'expo-router';
import { useCallback, useEffect, useMemo, useRef, useState, type ComponentProps, type ComponentRef, type ReactNode, type RefObject } from 'react';
import { Animated, BackHandler, Image, type ImageSourcePropType, Keyboard, KeyboardAvoidingView, PanResponder, Platform, Pressable, ScrollView, StyleSheet, useWindowDimensions, View } from 'react-native';
import { SafeAreaView, useSafeAreaInsets } from 'react-native-safe-area-context';

import { BAR_HEIGHT, mapHeight, SHEET_OVERLAP } from './map-props';
import type { Vehicle } from './ride';

const PANEL_SHARE = 0.4;
const [QUICK_SIZE, QUICK_GAP] = [52, 30];
const TAXI: Record<string, string> = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };

export function useBack(onBack: () => void) {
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

type Quick = { label: string; image: ImageSourcePropType; findY: () => number };
type Full = { isOn: boolean; findY: () => number; onArea: (height: number) => void; sheet: RefObject<{ open: () => void; stay: () => void }> };
type MapPageProps = { full?: Full; inset?: number; lowest?: number; quick?: Quick; title: string; subtitle?: string; footer?: ReactNode; isMapSmall?: boolean; map: ((height: number) => ReactNode) | null; onBack: () => void; children: ReactNode };

export function MapPage({ full, inset = 16, lowest, title, subtitle, footer, quick, isMapSmall, map, onBack, children }: MapPageProps) {
  const { top } = useSafeAreaInsets();
  const [area, setArea] = useState(useWindowDimensions().height);
  const [wanted, setWanted] = useState<number | null>(null);
  const [isTyping, setTyping] = useState(false);
  const height = mapHeight(wanted, area, lowest);
  const shown = isTyping ? top + BAR_HEIGHT + SHEET_OVERLAP : height;
  const [live] = useState(() => new Animated.Value(height));
  const isBig = height >= mapHeight(null, area, lowest);
  useEffect(() => {
    const listeners = [Keyboard.addListener('keyboardDidShow', () => setTyping(true)), Keyboard.addListener('keyboardDidHide', () => setTyping(false))];
    return () => listeners.forEach((listener) => listener.remove());
  }, []);
  useEffect(() => setWanted(isMapSmall ? 0 : null), [isMapSmall]);
  useEffect(() => live.setValue(shown), [shown, live]);
  const scroll = useRef<ComponentRef<typeof ScrollView>>(null);
  const resize = (to: number | null) => {
    const next = mapHeight(to, area, lowest);
    Animated.timing(live, { toValue: next, duration: 200, useNativeDriver: false }).start(() => setWanted(next));
  };
  const drag = useMemo(() => {
    let from = 0;
    const at = (y: number) => mapHeight(height + y - from, area, lowest);
    return PanResponder.create({
      onStartShouldSetPanResponderCapture: ({ nativeEvent }) => {
        from = nativeEvent.pageY;
        return false;
      },
      onMoveShouldSetPanResponderCapture: (_, { dy }) => Math.abs(dy) > 4,
      onPanResponderMove: (_, { moveY }) => live.setValue(at(moveY)),
      onPanResponderRelease: ({ nativeEvent }) => setWanted(at(nativeEvent.pageY)),
      onPanResponderTerminate: () => live.setValue(height),
      onPanResponderTerminationRequest: () => false,
    });
  }, [height, area, live, lowest]);
  const canDrag = !!map && !isTyping;
  const isFull = !!full?.isOn;
  const showQuick = () => {
    resize(0);
    scroll.current?.scrollTo({ y: quick?.findY() });
  };
  const stayOnFull = () => {
    if (isFull) scroll.current?.scrollTo({ y: full.findY(), animated: false });
  };
  if (full) full.sheet.current = { open: showQuick, stay: stayOnFull };
  return (
    <SafeAreaView style={styles.page} edges={map ? ['left', 'right', 'bottom'] : undefined}>
      {map ? null : (
        <View style={styles.bar}>
          <BackButton onPress={onBack} />
          <Logo />
        </View>
      )}
      <KeyboardAvoidingView style={styles.sheet} behavior={Platform.OS === 'ios' ? 'padding' : undefined} onLayout={({ nativeEvent: { layout } }) => {
        setArea(layout.height);
        full?.onArea(layout.height);
      }}>
        {map ? <Animated.View importantForAccessibility={isFull ? 'no-hide-descendants' : 'auto'} accessibilityElementsHidden={isFull} style={{ height: isFull ? SHEET_OVERLAP : live }}>{map(height)}</Animated.View> : null}
        <View style={[styles.sheet, map ? styles.overlap : null, isFull ? styles.square : null]}>
          <View {...(canDrag ? drag.panHandlers : null)} style={[styles.head, isFull ? styles.gone : null]}>
            {canDrag ? (
              <Pressable onPress={() => resize(isBig ? 0 : null)} accessibilityRole="button" accessibilityLabel={isBig ? '지도 작게 보기' : '지도 크게 보기'} style={styles.grip}>
                <View style={styles.gripLine} />
              </Pressable>
            ) : <View style={styles.grip} />}
            <Text accessibilityRole="header" style={styles.title}>{title}</Text>
          </View>
          <ScrollView ref={scroll} keyboardShouldPersistTaps="handled" scrollEnabled={!isFull} onLayout={stayOnFull} onContentSizeChange={stayOnFull}>
            <View style={[styles.body, styles.under]}>
              {subtitle ? <Text style={styles.subtitle}>{subtitle}</Text> : null}
              {children}
            </View>
          </ScrollView>
          {footer ? <View style={styles.footer}>{footer}</View> : null}
        </View>
        {quick && canDrag && !isFull ? (
          <Animated.View style={[styles.quickPlace, { top: Animated.subtract(live, SHEET_OVERLAP + QUICK_GAP + QUICK_SIZE) }]}>
            <Pressable
              accessibilityRole="button" accessibilityLabel={quick.label} style={({ pressed }) => [styles.quick, pressed ? { opacity: 0.7 } : null]}
              onPress={showQuick}>
              <Image source={quick.image} accessible={false} style={styles.quickImage} />
            </Pressable>
          </Animated.View>
        ) : null}
      </KeyboardAvoidingView>
      {map ? <View style={[styles.float, { top: top + 4, left: inset }]}><BackButton onPress={onBack} /></View> : null}
    </SafeAreaView>
  );
}

type RideMapPageProps = { title: string; subtitle: string; map: (height: number) => ReactNode; onBack: () => void; children: ReactNode };

export function RideMapPage({ title, subtitle, map, onBack, children }: RideMapPageProps) {
  const { top } = useSafeAreaInsets();
  const { height: screen } = useWindowDimensions();
  const [height, setHeight] = useState(0);
  return (
    <SafeAreaView style={styles.page} edges={['left', 'right', 'bottom']}>
      <View style={styles.big} onLayout={({ nativeEvent: { layout } }) => setHeight(layout.height)}>{height ? map(height) : null}</View>
      <View style={[styles.overlap, styles.panel, { maxHeight: screen * PANEL_SHARE }]}>
        <ScrollView>
          <View style={[styles.body, styles.tight]}>
            <View style={styles.titles}>
              <Text accessibilityRole="header" style={styles.title}>{title}</Text>
              <Text style={styles.subtitle}>{subtitle}</Text>
            </View>
            {children}
          </View>
        </ScrollView>
      </View>
      <View style={[styles.float, { top: top + 4 }]}><BackButton onPress={onBack} /></View>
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
  bar: { minHeight: BAR_HEIGHT, paddingHorizontal: 16, flexDirection: 'row', alignItems: 'center', gap: 8 },
  sheet: { flex: 1, backgroundColor: color.white },
  float: { position: 'absolute', left: 16, width: 40, height: 40, borderRadius: 20, alignItems: 'center', justifyContent: 'center', backgroundColor: color.white, shadowColor: color.ink, shadowOpacity: 0.16, shadowRadius: 8, shadowOffset: { width: 0, height: 2 }, elevation: 4 },
  quickPlace: { position: 'absolute', right: 16 },
  quick: { width: QUICK_SIZE, height: QUICK_SIZE, borderRadius: QUICK_SIZE / 2, alignItems: 'center', justifyContent: 'center', backgroundColor: color.white, shadowColor: color.ink, shadowOpacity: 0.16, shadowRadius: 8, shadowOffset: { width: 0, height: 2 }, elevation: 4 },
  quickImage: { width: 32, height: 30, resizeMode: 'contain' },
  footer: { width: '100%', maxWidth: 480, alignSelf: 'center', paddingHorizontal: 20, paddingTop: 8, paddingBottom: 12 },
  overlap: { overflow: 'hidden', marginTop: -SHEET_OVERLAP, borderTopLeftRadius: SHEET_OVERLAP, borderTopRightRadius: SHEET_OVERLAP },
  body: { padding: 20, gap: 20, width: '100%', maxWidth: 480, alignSelf: 'center' },
  big: { flex: 1 },
  panel: { backgroundColor: color.white },
  tight: { gap: 12, paddingBottom: 12 },
  titles: { gap: 4 },
  title: { fontSize: size.title, fontWeight: '800', letterSpacing: -0.4, color: color.ink },
  head: { width: '100%', maxWidth: 480, alignSelf: 'center', paddingHorizontal: 20, paddingBottom: 6 },
  grip: { minHeight: 32, alignItems: 'center', justifyContent: 'center' },
  gripLine: { width: 40, height: 5, borderRadius: 3, backgroundColor: color.border },
  under: { paddingTop: 0 },
  square: { borderTopLeftRadius: 0, borderTopRightRadius: 0 },
  gone: { display: 'none' },
  subtitle: { fontSize: size.text, lineHeight: 20, color: color.sub },
  danger: { minHeight: 44, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 8 },
  dangerText: { fontSize: size.item, fontWeight: '700', color: color.bad },
});
