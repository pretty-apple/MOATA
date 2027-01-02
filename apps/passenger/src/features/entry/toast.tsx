import { color, Icon, size, Text } from '@moata/shared';
import { useEffect, useState } from 'react';
import { AccessibilityInfo, Platform, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

const SHOW_MS = 3000;
let put: (shown: { message: string }) => void = () => {};

export const showToast = (message: string) => put({ message });

export function Toast() {
  const { bottom } = useSafeAreaInsets();
  const [shown, setShown] = useState({ message: '' });

  useEffect(() => {
    put = setShown;
    return () => {
      put = () => {};
    };
  }, []);
  useEffect(() => {
    if (!shown.message) return;
    if (Platform.OS === 'ios') AccessibilityInfo.announceForAccessibility(shown.message);
    const timer = setTimeout(() => setShown({ message: '' }), SHOW_MS);
    return () => clearTimeout(timer);
  }, [shown]);

  if (!shown.message) return null;
  return (
    <View pointerEvents="none" accessibilityLiveRegion="polite" style={[styles.place, { bottom: bottom + 80 }]}>
      <View style={styles.toast}>
        <Icon name="checked" size={18} tint={color.primarySoft} />
        <Text style={styles.text}>{shown.message}</Text>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  place: { position: 'absolute', left: 20, right: 20, alignItems: 'center' },
  toast: { minHeight: 46, paddingHorizontal: 18, paddingVertical: 12, flexDirection: 'row', alignItems: 'center', gap: 8, borderRadius: 23, backgroundColor: color.ink },
  text: { flexShrink: 1, fontSize: size.text, fontWeight: '600', color: color.white },
});
