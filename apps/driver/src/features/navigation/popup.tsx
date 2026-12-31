import { color } from '@moata/shared';
import type { ReactNode } from 'react';
import { Modal, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

export function Popup({ visible, onClose, children }: { visible: boolean; onClose: () => void; children: ReactNode }) {
  const { bottom } = useSafeAreaInsets();
  return (
    <Modal visible={visible} transparent animationType="slide" onRequestClose={onClose}>
      <View style={styles.back}>
        <View accessibilityViewIsModal style={[styles.sheet, { paddingBottom: bottom + 16 }]}>
          <View style={styles.handle} />
          {children}
        </View>
      </View>
    </Modal>
  );
}

const styles = StyleSheet.create({
  back: { flex: 1, justifyContent: 'flex-end', backgroundColor: color.dim },
  sheet: { paddingHorizontal: 20, paddingTop: 11, gap: 16, borderTopLeftRadius: 24, borderTopRightRadius: 24, backgroundColor: color.white },
  handle: { alignSelf: 'center', width: 33, height: 4, borderRadius: 2, backgroundColor: color.border },
});
