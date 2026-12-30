import { Image, Pressable, StyleSheet, View } from 'react-native';

import { color, size } from './theme';
import { Text } from './ui';

const ICONS = {
  taxi: [require('../assets/main-bar/taxi-on.png'), require('../assets/main-bar/taxi-off.png')],
  find: [require('../assets/main-bar/find-on.png'), require('../assets/main-bar/find-off.png')],
  list: [require('../assets/main-bar/list-on.png'), require('../assets/main-bar/list-off.png')],
  user: [require('../assets/main-bar/user-on.png'), require('../assets/main-bar/user-off.png')],
};

export type MainBarItem = { name: string; icon: keyof typeof ICONS; onPress?: () => void };

export function MainBar({ items, active, disabled }: { items: MainBarItem[]; active: string; disabled?: boolean }) {
  return (
    <View accessibilityRole="tablist" style={styles.bar}>
      {items.map(({ name, icon, onPress }) => {
        const isOn = name === active;
        const isOff = disabled || !onPress;
        return (
          <Pressable
            key={name} onPress={onPress} disabled={isOff} accessibilityRole="tab" accessibilityLabel={name} accessibilityState={{ disabled: isOff, selected: isOn }}
            style={({ pressed }) => [styles.tab, isOff && !isOn ? { opacity: 0.45 } : pressed ? { opacity: 0.6 } : null]}>
            <Image source={ICONS[icon][isOn ? 0 : 1]} style={styles.icon} />
            <Text maxFontSizeMultiplier={1.5} style={[styles.name, isOn ? styles.nameOn : null]}>{name}</Text>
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
  name: { fontSize: size.tiny, fontWeight: '500', letterSpacing: -0.12, textAlign: 'center', color: color.sub },
  nameOn: { fontWeight: '800', color: color.primaryText },
});
