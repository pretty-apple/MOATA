import { color, Icon, size, Text } from '@moata/shared';
import { useEffect, useState } from 'react';
import { AccessibilityInfo, Platform, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { api, type Me, useSession } from './api';

const SHOW_MS = 3000;

export function LoginToast() {
  const { tokens, session } = useSession();
  const { bottom } = useSafeAreaInsets();
  const [first] = useState(session);
  const [message, setMessage] = useState('');
  const isNew = !!tokens && session !== first;

  useEffect(() => {
    if (!isNew) return;
    let isHere = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const show = (text: string) => {
      if (!isHere) return;
      setMessage(text);
      if (Platform.OS === 'ios') AccessibilityInfo.announceForAccessibility(text);
      timer = setTimeout(() => setMessage(''), SHOW_MS);
    };
    api.inSession(session)<Me>('GET', '/customer/accounts/me').then(({ name }) => show(`${name}님, 로그인했습니다`), () => show('로그인했습니다'));
    return () => {
      isHere = false;
      clearTimeout(timer);
      setMessage('');
    };
  }, [isNew, session]);

  if (!message) return null;
  return (
    <View pointerEvents="none" accessibilityLiveRegion="polite" style={[styles.place, { bottom: bottom + 80 }]}>
      <View style={styles.toast}>
        <Icon name="checked" size={18} tint={color.primarySoft} />
        <Text style={styles.text}>{message}</Text>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  place: { position: 'absolute', left: 20, right: 20, alignItems: 'center' },
  toast: { minHeight: 46, paddingHorizontal: 18, paddingVertical: 12, flexDirection: 'row', alignItems: 'center', gap: 8, borderRadius: 23, backgroundColor: color.ink },
  text: { flexShrink: 1, fontSize: size.text, fontWeight: '600', color: color.white },
});
