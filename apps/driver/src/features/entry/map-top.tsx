import { color, Icon, PICTURES } from '@moata/shared';
import { useRouter } from 'expo-router';
import type { ReactNode } from 'react';
import { Image, Pressable, StyleSheet, View } from 'react-native';

import { useAlerts } from '../alerts/use-alerts';

/** 지도 위에 띄우는 동그라미 버튼 */
export function Round({ label, onPress, children }: { label: string; onPress: () => void; children: ReactNode }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={label} style={({ pressed }) => [styles.round, pressed ? { opacity: 0.8 } : null]}>
      {children}
    </Pressable>
  );
}

/** 로고와 메인바가 없는 지도 화면의 위쪽 버튼 */
export function MapTop({ onBack }: { onBack: () => void }) {
  const router = useRouter();
  const hasAlerts = useAlerts().length > 0;
  return (
    <View pointerEvents="box-none" style={styles.top}>
      <Round label="뒤로" onPress={onBack}><Image source={PICTURES.back} style={{ width: 10, height: 17 }} /></Round>
      <View pointerEvents="none" style={styles.fill} />
      <Round label="메뉴" onPress={() => router.push('/me')}>
        <View style={styles.menu}><View style={styles.line} /><View style={styles.line} /><View style={styles.line} /></View>
      </Round>
      <Round label={hasAlerts ? '알림, 확인할 것이 있어요' : '알림'} onPress={() => router.push('/alerts')}>
        <Icon name="bell" size={22} tint={color.ink} />
        {hasAlerts ? <View style={styles.dot} /> : null}
      </Round>
    </View>
  );
}

const styles = StyleSheet.create({
  top: { flexDirection: 'row', gap: 10 },
  fill: { flex: 1 },
  round: { width: 48, height: 48, borderRadius: 24, alignItems: 'center', justifyContent: 'center', backgroundColor: color.white, boxShadow: `0px 2px 10px ${color.ink}26` },
  menu: { gap: 4 },
  line: { width: 18, height: 2, borderRadius: 1, backgroundColor: color.ink },
  dot: { position: 'absolute', top: 11, right: 12, width: 9, height: 9, borderRadius: 5, borderWidth: 1, borderColor: color.white, backgroundColor: color.primary },
});
