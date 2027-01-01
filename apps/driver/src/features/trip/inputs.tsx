import { color, digits, Field, Icon, size, Text } from '@moata/shared';
import { useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';

import { meterProblem } from './rules';

type MeterFieldProps = { text: string; onChange: (text: string) => void; last: number | null; disabled: boolean; autoFocus?: boolean };

export function MeterField({ text, onChange, last, disabled, autoFocus }: MeterFieldProps) {
  const problem = text ? meterProblem(text, last) : '';
  return (
    <Field
      label="최종 미터 금액 (원)" value={text} onChangeText={(value) => onChange(digits(value))} keyboardType="number-pad" maxLength={10} autoFocus={autoFocus}
      editable={!disabled} ok={!problem}
      hint={problem || (text ? `${Number(text).toLocaleString('ko-KR')}원` : last === null ? '미터기에 나온 금액을 그대로 적어 주세요.' : `앞에서 입력한 금액은 ${last.toLocaleString('ko-KR')}원이에요.`)}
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

type SelectProps<T> = { label: string; items: readonly (readonly [T, string])[]; value: T | null; disabled: boolean; onChange: (value: T) => void };

export function Select<T extends string>({ label, items, value, disabled, onChange }: SelectProps<T>) {
  const [open, setOpen] = useState(false);
  const chosen = items.find(([one]) => one === value)?.[1];
  return (
    <View style={styles.group}>
      <Text style={styles.label}>{label}</Text>
      <Pressable
        onPress={() => setOpen(!open)} disabled={disabled} accessibilityRole="button" accessibilityLabel={`${label} ${chosen ?? '고르기'}`}
        accessibilityState={{ expanded: open, disabled }} style={styles.select}>
        <Text style={[styles.selected, chosen ? null : { color: color.sub }]}>{chosen ?? '사유를 골라 주세요'}</Text>
        <View style={open ? { transform: [{ rotate: '180deg' }] } : null}><Icon name="down" tint={color.faint} /></View>
      </Pressable>
      {open ? (
        <View accessibilityRole="radiogroup" style={styles.group}>
          {items.map(([one, title]) => (
            <Option
              key={one} title={title} chosen={value === one} disabled={disabled}
              onPress={() => {
                onChange(one);
                setOpen(false);
              }}
            />
          ))}
        </View>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  group: { gap: 8 },
  label: { fontSize: size.text, fontWeight: '700', color: color.ink },
  select: { minHeight: 48, flexDirection: 'row', alignItems: 'center', gap: 8, paddingHorizontal: 14, borderWidth: 1, borderColor: color.border, borderRadius: 12, backgroundColor: color.field },
  selected: { flex: 1, fontSize: size.body, fontWeight: '600', color: color.ink },
  option: { minHeight: 48, flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 14, paddingVertical: 10, borderWidth: 1, borderColor: color.border, borderRadius: 12, backgroundColor: color.white },
  chosen: { borderColor: color.primary, backgroundColor: color.tintStrong },
  dot: { width: 18, height: 18, borderRadius: 9, borderWidth: 2, borderColor: color.faint, backgroundColor: color.white },
  chosenDot: { borderWidth: 6, borderColor: color.primary },
  text: { flex: 1, fontSize: size.body, fontWeight: '700', color: color.ink },
});
