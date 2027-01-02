import { BackButton, Badge, color, Icon, size, Text } from '@moata/shared';
import { useEffect, useState, type ReactNode } from 'react';
import { ActivityIndicator, Image, ScrollView, StyleSheet, View as Box } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { useBack } from './parts';
import { canLeaveWait, waitText, type View } from './ride';

const SCENE = require('../../../assets/riding/alighted.png');

function Pill({ icon, text, isStrong, left, top }: { icon: ReactNode; text: string; isStrong?: boolean; left: number; top: number }) {
  return (
    <Box style={[styles.pill, isStrong && styles.strong, { left, top }]}>
      {icon}
      <Text maxFontSizeMultiplier={1.1} style={[styles.pillText, isStrong && styles.strongText]}>{text}</Text>
    </Box>
  );
}

export function FareWait({ view, report, onBack }: { view: Extract<View, { stage: 'OVER' }>; report: ReactNode; onBack: () => void }) {
  useBack(onBack);
  const [canAlarm, setCanAlarm] = useState(false);
  useEffect(() => {
    import('expo-notifications').then((push) => push.getPermissionsAsync()).then(({ granted }) => setCanAlarm(granted), () => {});
  }, []);
  const { note, party, fare, tips } = waitText(view, canAlarm);
  return (
    <SafeAreaView style={styles.screen}>
      <ScrollView contentContainerStyle={styles.body}>
        <Box style={styles.head}>
          {canLeaveWait(view) ? <Box style={styles.back}><BackButton onPress={onBack} /></Box> : null}
          <Badge text="하차 완료" />
          <Text accessibilityRole="header" style={styles.title}>택시에서 내렸어요</Text>
          <Text accessibilityLiveRegion="polite" style={styles.note}>{note}</Text>
        </Box>
        <Box style={styles.scene}>
          <Image source={SCENE} style={styles.picture} />
          <Pill icon={<Icon name="checked" size={16} />} text="내 하차 확인됨" left={168} top={15} />
          {party ? <Pill icon={<Icon name="clock" size={16} tint={color.primary} />} text={party} left={197} top={53} /> : null}
          <Pill isStrong icon={<ActivityIndicator size="small" color={color.primary} style={styles.spin} />} text={fare} left={170} top={197} />
        </Box>
        <Box style={styles.tips}>
          <Box style={styles.row}>
            <Icon name="info" size={18} tint={color.primary} />
            <Text style={styles.tipsTitle}>알아두세요</Text>
          </Box>
          {tips.map((tip) => (
            <Box key={tip} style={styles.tip}>
              <Text style={styles.tipText}>•</Text>
              <Text style={[styles.tipText, styles.fill]}>{tip}</Text>
            </Box>
          ))}
        </Box>
        {report}
      </ScrollView>
      <Box style={styles.bar}>
        <Box style={styles.row}>
          <ActivityIndicator size="small" color={color.primary} />
          <Text style={styles.wait}>잠시만 기다려 주세요 · 15초마다 자동 확인 중</Text>
        </Box>
        <Text style={styles.next}>요금이 정해지면 바로 결제 화면으로 넘어가요.</Text>
      </Box>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: color.white },
  body: { gap: 32, padding: 20 },
  fill: { flex: 1 },
  row: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  head: { alignItems: 'center', gap: 10 },
  back: { position: 'absolute', left: -4, top: 0, height: 29, justifyContent: 'center' },
  title: { fontSize: 32, fontWeight: '800', color: color.ink, textAlign: 'center' },
  note: { fontSize: size.body, color: color.sub, textAlign: 'center' },
  scene: { width: 329, height: 262, alignSelf: 'center' },
  picture: { width: 329, height: 262 },
  pill: {
    position: 'absolute', flexDirection: 'row', alignItems: 'center', gap: 6, height: 32, paddingHorizontal: 10, borderRadius: 9,
    borderWidth: 1, borderColor: color.line, backgroundColor: color.white, boxShadow: '0 3px 8px #5B43BE24',
  },
  strong: { borderColor: color.primarySoft, backgroundColor: color.tint },
  pillText: { fontSize: size.note, fontWeight: '700', color: color.ink },
  strongText: { color: color.primaryText },
  spin: { width: 16, height: 16, transform: [{ scale: 0.8 }] },
  tips: { gap: 8, padding: 16, borderRadius: 14, borderWidth: 1, borderColor: color.border, backgroundColor: color.tintStrong },
  tipsTitle: { fontSize: size.body, fontWeight: '700', color: color.ink },
  tip: { flexDirection: 'row', gap: 8, paddingLeft: 6 },
  tipText: { fontSize: size.text, lineHeight: 20, color: color.ink },
  bar: { alignItems: 'center', gap: 4, paddingHorizontal: 20, paddingVertical: 14, borderTopWidth: 1, borderTopColor: color.line, backgroundColor: color.white },
  wait: { flexShrink: 1, fontSize: size.text, fontWeight: '700', color: color.ink },
  next: { fontSize: size.note, color: color.sub, textAlign: 'center' },
});
