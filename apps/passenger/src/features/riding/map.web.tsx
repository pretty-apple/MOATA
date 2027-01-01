import { color, Text } from '@moata/shared';
import { StyleSheet, View } from 'react-native';

import { type MapProps, type PinMapProps } from './map-props';

export function RideMap(_: MapProps) {
  return <View style={styles.box}><Text style={styles.text}>지도는 아이폰·안드로이드 앱에서만 볼 수 있어요</Text></View>;
}

export function PinMap(_: PinMapProps) {
  return <RideMap line={[]} pins={[]} car={null} fit={0} height={0} />;
}

const styles = StyleSheet.create({
  box: { height: '100%', paddingTop: 100, paddingHorizontal: 24, paddingBottom: 24, alignItems: 'center', justifyContent: 'center', backgroundColor: color.canvas },
  text: { fontSize: 14, lineHeight: 20, textAlign: 'center', color: color.sub },
});
