import { color, Icon, moveOf, size, Text } from '@moata/shared';
import { useFocusEffect, usePathname, useRouter } from 'expo-router';
import { useCallback, useRef, useState } from 'react';
import { Alert, Image, Pressable, StyleSheet, View } from 'react-native';

import { api } from '../auth/api';
import { callTabHref } from '../call-recovery/screen';
import { PATHS } from '../ride-request/handoff';

const HOUSE = require('../../../assets/home/house.png');
const TABS = [
  { name: '택시 호출', href: PATHS.route, on: require('@moata/shared/assets/main-bar/taxi-on.png'), off: require('@moata/shared/assets/main-bar/taxi-off.png') },
  { name: '알림', href: '/me/notifications' },
  { name: '홈', href: '/' },
  { name: '이용 내역', href: '/me/trips', on: require('@moata/shared/assets/main-bar/list-on.png'), off: require('@moata/shared/assets/main-bar/list-off.png') },
  { name: '마이', href: '/me', on: require('@moata/shared/assets/main-bar/user-on.png'), off: require('@moata/shared/assets/main-bar/user-off.png') },
] as const;
const ROOTS = TABS.map(({ href }) => href).filter((href) => href !== PATHS.route);

function useCallTaxi() {
  const router = useRouter();
  const path = usePathname();
  const isBusy = useRef(false);
  const visit = useRef(0);
  useFocusEffect(
    useCallback(
      () => () => {
        visit.current++;
        isBusy.current = false;
      },
      [],
    ),
  );
  return async function callTaxi() {
    if (isBusy.current) return;
    isBusy.current = true;
    const mine = visit.current;
    const ongoing = await api.request<Parameters<typeof callTabHref>[0]>('GET', '/customer/calls/current').catch(() => undefined);
    if (mine !== visit.current) return;
    isBusy.current = false;
    if (ongoing === undefined)
      return Alert.alert('진행 중인 호출을 확인하지 못했어요', '인터넷 연결을 확인하고 다시 시도해 주세요.', [{ text: '닫기', style: 'cancel' }, { text: '다시 시도', onPress: () => void callTaxi() }]);
    if (ongoing && path.startsWith(`/calls/${ongoing.call.call_id}`)) return;
    if (!ongoing && path.startsWith(PATHS.route)) router.dismissTo(PATHS.route);
    else router.push(callTabHref(ongoing));
  };
}

function useUnread() {
  const [hasUnread, setUnread] = useState(false);
  useFocusEffect(
    useCallback(() => {
      let isHere = true;
      api.request<{ items: unknown[] }>('GET', '/customer/me/notifications?is_read=false&size=1').then(({ items }) => isHere && setUnread(items.length > 0), () => {});
      return () => {
        isHere = false;
      };
    }, []),
  );
  return hasUnread;
}

export function MainBar({ active }: { active: (typeof TABS)[number]['name'] }) {
  const router = useRouter();
  const path = usePathname();
  const hasUnread = useUnread();
  const callTaxi = useCallTaxi();
  return (
    <View accessibilityRole="tablist" style={styles.bar}>
      {TABS.map((tab) => {
        const isOn = tab.name === active;
        const hasDot = tab.name === '알림' && hasUnread;
        const go = () => {
          if (tab.href === PATHS.route) return void callTaxi();
          const move = moveOf(path, tab.href, ROOTS);
          if (move !== 'none') router[move](tab.href);
        };
        return (
          <Pressable
            key={tab.name} onPress={go} accessibilityRole="tab" accessibilityLabel={hasDot ? '알림, 읽지 않은 알림 있음' : tab.name} accessibilityState={{ selected: isOn }}
            style={({ pressed }) => [styles.tab, pressed ? { opacity: 0.6 } : null]}>
            <View>
              {'on' in tab ? <Image source={isOn ? tab.on : tab.off} style={styles.icon} /> : tab.href === '/' ? (
                <Image source={HOUSE} tintColor={isOn ? color.primary : color.faint} style={styles.house} />
              ) : <Icon name="bell" size={24} tint={isOn ? color.primary : color.faint} />}
              {hasDot ? <View style={styles.dot} /> : null}
            </View>
            <Text maxFontSizeMultiplier={1.5} style={[styles.name, isOn ? styles.nameOn : null]}>{tab.name}</Text>
          </Pressable>
        );
      })}
    </View>
  );
}

const styles = StyleSheet.create({
  bar: { minHeight: 64, paddingHorizontal: 2, flexDirection: 'row', borderTopWidth: 1, borderTopColor: color.line, backgroundColor: color.white },
  tab: { flex: 1, minHeight: 63, paddingVertical: 6, alignItems: 'center', justifyContent: 'center', gap: 3 },
  icon: { width: 24, height: 24 },
  house: { width: 32, height: 32, margin: -4 },
  dot: { position: 'absolute', top: -1, right: -2, width: 8, height: 8, borderRadius: 4, backgroundColor: color.bad },
  name: { fontSize: size.tiny, fontWeight: '500', letterSpacing: -0.12, textAlign: 'center', color: color.sub },
  nameOn: { fontWeight: '800', color: color.primaryText },
});
