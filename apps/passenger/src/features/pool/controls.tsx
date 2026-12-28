import { Button, Failure, Rows, Theme, color } from '@moata/shared';
import { useContext, useEffect, useRef } from 'react';
import { Platform, Pressable, StyleSheet, Text, View } from 'react-native';

import type { LimitChanges, LimitName, Limits } from './api';
import { LABELS, LIMITS, OPTIONS, TEXT, chooseLimit, limitText, radioKey, radioRefocus, radioTab, type Failed } from './state';

export const LimitRows = ({ saved }: { saved: Limits }) => <Rows items={LIMITS.map((name) => [LABELS[name], limitText(name, saved[name])])} />;

type Props = { saved: Limits; draft: LimitChanges; disabled: boolean; isOpen?: (name: LimitName, value: number) => boolean; onChange: (draft: LimitChanges) => void };

export function LimitControls({ saved, draft, disabled, isOpen = () => true, onChange }: Props) {
  const theme = useContext(Theme);
  const radios = useRef(new Map<string, { focus: () => void } | null>());
  const lastUsable = useRef(new Map<LimitName, { chosen: number | null; open: number[] }>());
  const opens = LIMITS.map((name) => OPTIONS[name].filter((value) => !disabled && isOpen(name, value)));
  const tabs = LIMITS.map((name, i) => radioTab(opens[i], () => false, draft[name] ?? saved[name]));
  // 웹에서 묶음의 선택이 바뀌거나 초점이 있던 선택지가 꺼졌을 때만 초점을 그 묶음의 Tab 대상으로 옮긴다.
  // 모두 꺼진 동안에는 옮기지도 기록하지도 않고, 다시 켜지면 꺼지기 전과 비교한다
  useEffect(() => {
    if (Platform.OS !== 'web') return;
    const focused: unknown = document.activeElement;
    LIMITS.forEach((name, i) => {
      if (tabs[i] === null) return;
      const chosen = draft[name] ?? saved[name];
      const before = lastUsable.current.get(name);
      lastUsable.current.set(name, { chosen, open: opens[i] });
      if (!focused || !before) return;
      const isFocused = (value: number) => radios.current.get(`${name} ${value}`) === focused;
      const isClosed = before.open.some((value) => isFocused(value) && !opens[i].includes(value));
      if (before.chosen === chosen && !isClosed) return;
      const next = radioRefocus(OPTIONS[name], tabs[i], isFocused);
      if (next !== null) radios.current.get(`${name} ${next}`)?.focus();
    });
  });
  return (
    <>
      {LIMITS.map((name, i) => {
        const chosen = draft[name] ?? saved[name];
        const isOffAt = (value: number) => disabled || !isOpen(name, value);
        const tab = tabs[i];
        const choose = (value: number) => onChange(chooseLimit(saved, draft, name, value));
        // react-native-web은 라디오의 Space와 화살표를 처리하지 않는다. 네이티브에는 넘기지 않는다
        const webProps = (value: number): object => (Platform.OS !== 'web' ? {} : {
          tabIndex: value === tab ? 0 : -1,
          onKeyDown: (event: Parameters<typeof radioKey>[0]) => {
            const next = radioKey(event, OPTIONS[name], isOffAt, value);
            if (next === null) return;
            if (next !== chosen) choose(next);
            radios.current.get(`${name} ${next}`)?.focus();
          },
        });
        return (
          <View key={name} role="radiogroup" aria-label={LABELS[name]}>
            <Text style={styles.label}>{LABELS[name]}</Text>
            <View style={styles.options}>
              {OPTIONS[name].map((value) => {
                const isChosen = chosen === value;
                const isOff = isOffAt(value);
                return (
                  <Pressable
                    key={value} role="radio" aria-checked={isChosen} aria-disabled={isOff} accessibilityLabel={`${LABELS[name]} ${limitText(name, value)}`}
                    ref={(radio) => void radios.current.set(`${name} ${value}`, radio)} {...webProps(value)}
                    disabled={isOff} onPress={() => choose(value)}
                    style={[styles.option, isChosen ? { backgroundColor: theme.tint, borderColor: theme.primary } : null, isOff ? styles.off : null]}>
                    <Text style={[styles.value, isChosen ? { color: theme.primary } : null]}>{limitText(name, value)}</Text>
                  </Pressable>
                );
              })}
            </View>
          </View>
        );
      })}
    </>
  );
}

export function LoadFailure({ failure, busy, onRetry }: { failure: Failed | null; busy: boolean; onRetry: () => void }) {
  if (!failure) return null;
  return (
    <>
      <Failure>{failure.message}</Failure>
      <Button kind="soft" title={TEXT.reload} busy={busy} onPress={onRetry} />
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
