import { color, size, Text } from '@moata/shared';
import { StyleSheet, View } from 'react-native';

import type { MapStop } from './map-props';

export const PIN = { width: 190, height: 52, anchor: { x: 0.5, y: 45 / 52 } };

export function Pin({ name, order, active }: Pick<MapStop, 'name' | 'order' | 'active'>) {
  return (
    <View collapsable={false} style={styles.stop}>
      <View style={[styles.bubble, active ? styles.activeBubble : null]}>
        {order ? <Text maxFontSizeMultiplier={1} style={[styles.order, active ? styles.activeText : null]}>{order}</Text> : null}
        <Text maxFontSizeMultiplier={1} numberOfLines={1} style={[styles.name, active ? styles.activeText : null]}>{name}</Text>
      </View>
      <View style={styles.stem} />
      <View style={[styles.dot, active ? styles.activeDot : null]} />
    </View>
  );
}

const styles = StyleSheet.create({
  stop: { width: PIN.width, height: PIN.height, alignItems: 'center' },
  bubble: { height: 30, paddingHorizontal: 10, borderRadius: 9, borderWidth: 1, borderColor: color.primarySoft, backgroundColor: color.white, flexDirection: 'row', alignItems: 'center', gap: 7 },
  activeBubble: { borderColor: color.primary, backgroundColor: color.primary },
  order: { fontSize: size.item, fontWeight: '800', color: color.primaryText },
  name: { flexShrink: 1, fontSize: size.item, fontWeight: '800', color: color.ink },
  activeText: { color: color.white },
  stem: { width: 2, height: 8, backgroundColor: color.primary },
  dot: { width: 14, height: 14, borderRadius: 7, borderWidth: 3, borderColor: color.primary, backgroundColor: color.white },
  activeDot: { borderColor: color.white, backgroundColor: color.primary },
});
