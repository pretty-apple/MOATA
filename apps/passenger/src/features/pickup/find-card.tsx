import { Icon, Text, color, gradient, size, type IconName } from '@moata/shared';
import { useEffect, useRef, useState } from 'react';
import { AccessibilityInfo, Animated, Image, Linking, Pressable, StyleSheet, useWindowDimensions, View } from 'react-native';

import { cardOf, noteOf, wrap, type Guidance } from './find';

const SIGNS: Partial<Record<Guidance['kind'], IconName>> = { WAIT: 'clock', CAR_LATE: 'clock', CAR_NEAR: 'pin', LOCATING: 'pin' };
const TURN_MS = 200;
const BIG_FONT = 1.3;

function Arrow({ turn, isStill }: { turn: number; isStill: boolean }) {
  const shown = useRef(turn);
  const [angle] = useState(() => new Animated.Value(turn));
  useEffect(() => {
    shown.current += wrap(turn - shown.current);
    if (isStill) return angle.setValue(shown.current);
    const moving = Animated.timing(angle, { toValue: shown.current, duration: TURN_MS, useNativeDriver: true });
    moving.start();
    return () => moving.stop();
  }, [turn, isStill, angle]);
  const rotate = angle.interpolate({ inputRange: [0, 360], outputRange: ['0deg', '360deg'] });
  return <Animated.Image source={require('../../../assets/riding/arrow.png')} style={[styles.arrow, { transform: [{ rotate }] }]} />;
}

function Sign({ guidance, isStill }: { guidance: Guidance; isStill: boolean }) {
  if (guidance.kind === 'CROSS') return <Image source={require('../../../assets/riding/crosswalk.png')} style={styles.sign} />;
  if ('turn' in guidance && guidance.turn !== null) return <Arrow turn={guidance.turn} isStill={isStill} />;
  const name = SIGNS[guidance.kind] ?? (guidance.kind === 'WALK' && guidance.isFar ? 'walk' : 'refresh');
  return <Icon name={name} size={30} tint={color.white} />;
}

type Props = { guidance: Guidance; walkSeconds: number | null; carSeconds: number | null; isDenied: boolean; isStill: boolean; top: number; onHeight: (height: number) => void };

export function FindCard({ guidance, walkSeconds, carSeconds, isDenied, isStill, top, onHeight }: Props) {
  const { title, sub } = cardOf(guidance, { walkSeconds, carSeconds, isDenied });
  const { fontScale } = useWindowDimensions();
  const needsPermission = guidance.kind === 'LOCATING' && isDenied;
  useEffect(() => {
    AccessibilityInfo.announceForAccessibility([title, sub, guidance.kind === 'CROSS' ? noteOf(guidance, null)?.title : ''].filter(Boolean).join('. '));
  }, [guidance.kind, needsPermission]);
  return (
    <View pointerEvents="box-none" style={[styles.place, { top }]}>
      <View style={styles.card} onLayout={({ nativeEvent: { layout } }) => onHeight(layout.height)}>
        <View style={styles.sign}><Sign guidance={guidance} isStill={isStill} /></View>
        <View style={[styles.body, fontScale > BIG_FONT ? styles.stack : null]}>
          <View accessible style={styles.words}>
            <Text style={styles.title}>{title}</Text>
            <Text style={styles.sub}>{sub}</Text>
          </View>
          {needsPermission ? (
            <Pressable onPress={() => void Linking.openSettings().catch(() => {})} accessibilityRole="button" accessibilityLabel="설정 열기" hitSlop={4} style={({ pressed }) => [styles.open, pressed ? { opacity: 0.7 } : null]}>
              <Text style={styles.openText}>설정 열기</Text>
            </Pressable>
          ) : null}
        </View>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  place: { position: 'absolute', left: 0, right: 0, paddingHorizontal: 20, alignItems: 'center' },
  card: { width: '100%', maxWidth: 440, minHeight: 64, paddingHorizontal: 16, paddingVertical: 11, borderRadius: 16, flexDirection: 'row', alignItems: 'center', gap: 12, backgroundColor: color.primary, backgroundImage: gradient },
  sign: { width: 40, height: 40, alignItems: 'center', justifyContent: 'center' },
  arrow: { width: 36, height: 36 },
  body: { flex: 1, flexDirection: 'row', alignItems: 'center', gap: 12 },
  stack: { flexDirection: 'column', alignItems: 'flex-start' },
  words: { flexGrow: 1, flexShrink: 1 },
  title: { fontSize: size.heading, lineHeight: 24, fontWeight: '800', color: color.white },
  sub: { fontSize: size.note, lineHeight: 18, fontWeight: '500', color: color.white },
  open: { minHeight: 36, paddingHorizontal: 12, borderRadius: 18, justifyContent: 'center', backgroundColor: color.white },
  openText: { fontSize: size.note, fontWeight: '700', color: color.primaryText },
});
