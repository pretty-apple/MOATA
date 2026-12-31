import { color } from '@moata/shared';
import type { ReactNode } from 'react';
import { Modal, ScrollView, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

/** 화면 가운데에 뜨는 창. 글자를 크게 써서 화면보다 길어지면 창 안에서 넘겨 본다. */
export function Popup({ visible, onClose, children }: { visible: boolean; onClose: () => void; children: ReactNode }) {
  const { top, bottom } = useSafeAreaInsets();
  return (
    <Modal visible={visible} transparent animationType="fade" onRequestClose={onClose}>
      <View style={[styles.dim, { paddingTop: top + 20, paddingBottom: bottom + 20 }]}>
        <View accessibilityViewIsModal style={styles.box}>
          <ScrollView style={styles.scroll} contentContainerStyle={styles.body} keyboardShouldPersistTaps="handled">{children}</ScrollView>
        </View>
      </View>
    </Modal>
  );
}

const styles = StyleSheet.create({
  dim: { flex: 1, justifyContent: 'center', paddingHorizontal: 20, backgroundColor: color.dim },
  box: { maxHeight: '100%', borderRadius: 20, overflow: 'hidden', backgroundColor: color.white },
  scroll: { flexGrow: 0, flexShrink: 1 },
  body: { padding: 20, gap: 18 },
});
