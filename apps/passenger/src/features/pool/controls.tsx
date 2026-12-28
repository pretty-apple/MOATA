import { Button, Failure, Rows, Theme, color } from '@moata/shared';
import { useContext } from 'react';
import { Pressable, StyleSheet, Text, View } from 'react-native';

import type { LimitChanges, LimitName, Limits } from './api';
import { LIMITS, OPTIONS, chooseLimit, type Failed } from './state';

const LABELS: Record<LimitName, string> = {
  walk_limit_minutes: '승차 지점까지 걷는 시간',
  wait_limit_minutes: '상대를 기다리는 시간',
  detour_limit_minutes: '돌아가는 시간',
  max_size: '함께 타는 최대 인원',
};
const limitText = (name: LimitName, value: number | null) => (value === null ? '정해지지 않음' : `${value}${name === 'max_size' ? '명' : '분'}`);

export const LimitRows = ({ saved }: { saved: Limits }) => <Rows items={LIMITS.map((name) => [LABELS[name], limitText(name, saved[name])])} />;

type Props = { saved: Limits; draft: LimitChanges; disabled: boolean; isOpen?: (name: LimitName, value: number) => boolean; onChange: (draft: LimitChanges) => void };

export function LimitControls({ saved, draft, disabled, isOpen = () => true, onChange }: Props) {
  const theme = useContext(Theme);
  return (
    <>
      {LIMITS.map((name) => (
        <View key={name} role="radiogroup" aria-label={LABELS[name]}>
          <Text style={styles.label}>{LABELS[name]}</Text>
          <View style={styles.options}>
            {OPTIONS[name].map((value) => {
              const isChosen = (draft[name] ?? saved[name]) === value;
              const isOff = disabled || !isOpen(name, value);
              return (
                <Pressable
                  key={value} role="radio" aria-checked={isChosen} aria-disabled={isOff} accessibilityLabel={`${LABELS[name]} ${limitText(name, value)}`}
                  disabled={isOff} onPress={() => onChange(chooseLimit(saved, draft, name, value))}
                  style={[styles.option, isChosen ? { backgroundColor: theme.tint, borderColor: theme.primary } : null, isOff ? styles.off : null]}>
                  <Text style={[styles.value, isChosen ? { color: theme.primary } : null]}>{limitText(name, value)}</Text>
                </Pressable>
              );
            })}
          </View>
        </View>
      ))}
    </>
  );
}

export function LoadFailure({ failure, busy, onRetry }: { failure: Failed | null; busy: boolean; onRetry: () => void }) {
  if (!failure) return null;
  return (
    <>
      <Failure>{failure.message}</Failure>
      <Button kind="soft" title="다시 불러오기" busy={busy} onPress={onRetry} />
    </>
  );
}

const styles = StyleSheet.create({
  label: { marginBottom: 8, fontSize: 14, fontWeight: '600', color: color.ink },
  options: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  option: { minHeight: 44, minWidth: 56, paddingHorizontal: 14, borderWidth: 1, borderRadius: 11, borderColor: color.line, alignItems: 'center', justifyContent: 'center' },
  off: { opacity: 0.45 },
  value: { fontSize: 15, fontWeight: '700', color: color.ink },
});
