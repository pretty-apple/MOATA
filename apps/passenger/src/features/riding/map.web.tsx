import { color, Text } from '@moata/shared';
import { StyleSheet, View } from 'react-native';

import { MAP_HEIGHT, type MapProps } from './map-props';

export function RideMap(_: MapProps) {
  return <View style={styles.box}><Text style={styles.text}>지도는 아이폰·안드로이드 앱에서만 볼 수 있어요</Text></View>;
}

const styles = StyleSheet.create({
  box: { height: MAP_HEIGHT, padding: 24, alignItems: 'center', justifyContent: 'center', backgroundColor: color.canvas },
  text: { fontSize: 14, lineHeight: 20, textAlign: 'center', color: color.sub },
});
