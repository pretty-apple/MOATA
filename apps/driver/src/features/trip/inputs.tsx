import { color, digits, Field, Text } from '@moata/shared';
import { Pressable, StyleSheet, View } from 'react-native';

import { meterProblem } from './rules';

type MeterFieldProps = { text: string; onChange: (text: string) => void; last: number | null; disabled: boolean; autoFocus?: boolean };

export function MeterField({ text, onChange, last, disabled, autoFocus }: MeterFieldProps) {
  const problem = text ? meterProblem(text, last) : '';
  return (
    <Field
      label="지금까지의 총액 (원)" value={text} onChangeText={(value) => onChange(digits(value))} keyboardType="number-pad" maxLength={10} autoFocus={autoFocus}
      editable={!disabled} ok={!problem}
      hint={problem || (last === null ? '미터기에 나온 금액을 그대로 적어 주세요.' : `앞에서 입력한 금액은 ${last.toLocaleString('ko-KR')}원이에요.`)}
    />
  );
}

export function Option({ title, chosen, disabled, onPress }: { title: string; chosen: boolean; disabled: boolean; onPress: () => void }) {
  return (
    <Pressable
      onPress={onPress} disabled={disabled} accessibilityRole="radio" accessibilityLabel={title} accessibilityState={{ checked: chosen, disabled }}
      style={[styles.option, chosen ? styles.chosen : null]}>
      <View style={[styles.dot, chosen ? styles.chosenDot : null]} />
      <Text style={styles.text}>{title}</Text>
    </Pressable>
  );
}

const styles = StyleSheet.create({
  option: { minHeight: 48, flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 15, paddingVertical: 10, borderWidth: 1.4, borderColor: '#f3f6fa', borderRadius: 12, backgroundColor: '#f3f6fa' },
  chosen: { borderColor: '#007d70', backgroundColor: '#e5f7f1' },
  dot: { width: 18, height: 18, borderRadius: 9, borderWidth: 2, borderColor: '#9baabd', backgroundColor: '#ffffff' },
  chosenDot: { borderWidth: 6, borderColor: '#007d70' },
  text: { flex: 1, fontSize: 16, fontWeight: '700', color: color.ink },
});
