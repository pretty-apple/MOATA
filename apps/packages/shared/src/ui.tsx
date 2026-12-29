import { createContext, useContext, useState, type ReactNode } from 'react';
import { ActivityIndicator, KeyboardAvoidingView, Platform, Pressable, ScrollView, StyleSheet, Text, TextInput, View, type TextInputProps } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

export const color = { ink: '#122440', sub: '#62728a', line: '#dbe3ee', ok: '#007d5a', bad: '#c9384b' };

export const Theme = createContext({ primary: '#205ff5', tint: '#edf4ff', field: '#ffffff', fieldLine: color.line });

type ScreenProps = { label?: string; title?: string; subtitle?: string; onBack?: () => void; progress?: number; footer?: ReactNode; children?: ReactNode };

export function Screen({ label, title, subtitle, onBack, progress, footer, children }: ScreenProps) {
  const theme = useContext(Theme);
  return (
    <SafeAreaView style={styles.screen}>
      <View style={styles.bar}>
        <Text style={styles.brand}>모아타</Text>
        {label ? <Text style={[styles.label, { color: theme.primary }]}>{label}</Text> : null}
      </View>
      <KeyboardAvoidingView style={styles.fill} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
        <ScrollView contentContainerStyle={styles.body} keyboardShouldPersistTaps="handled">
          {title ? (
            <View style={styles.titleRow}>
              {onBack ? (
                <Pressable onPress={onBack} accessibilityRole="button" accessibilityLabel="뒤로" hitSlop={12} style={styles.back}>
                  <Text style={styles.backMark}>‹</Text>
                </Pressable>
              ) : null}
              <Text accessibilityRole="header" style={styles.title}>{title}</Text>
            </View>
          ) : null}
          {subtitle ? <Text style={styles.subtitle}>{subtitle}</Text> : null}
          {progress ? (
            <View style={[styles.track, { backgroundColor: theme.tint }]}>
              <View style={{ width: `${progress * 100}%`, height: 4, borderRadius: 2, backgroundColor: theme.primary }} />
            </View>
          ) : null}
          <View style={styles.content}>{children}</View>
          {footer ? <View style={styles.footer}>{footer}</View> : null}
        </ScrollView>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

type FieldProps = TextInputProps & { label: string; hint?: string; ok?: boolean; right?: ReactNode };

export function Field({ label, hint, ok, right, ...input }: FieldProps) {
  const theme = useContext(Theme);
  const [focused, setFocused] = useState(false);
  return (
    <View>
      <Text style={styles.fieldLabel}>{label}</Text>
      <View style={[styles.field, { backgroundColor: theme.field, borderColor: focused ? theme.primary : theme.fieldLine }]}>
        <TextInput
          accessibilityLabel={label}
          autoCapitalize="none"
          autoCorrect={false}
          placeholderTextColor="#8a97aa"
          {...input}
          onFocus={() => setFocused(true)}
          onBlur={() => setFocused(false)}
          style={styles.input}
        />
        {right}
      </View>
      {hint ? <Text accessibilityLiveRegion="polite" style={[styles.hint, { color: ok ? color.ok : color.bad }]}>{hint}</Text> : null}
    </View>
  );
}

type ButtonProps = { title: string; onPress: () => void; kind?: 'primary' | 'soft' | 'kakao' | 'plain'; small?: boolean; busy?: boolean; disabled?: boolean };

export function Button({ title, onPress, kind = 'primary', small, busy, disabled }: ButtonProps) {
  const theme = useContext(Theme);
  const [background, text] = {
    primary: [theme.primary, '#ffffff'],
    soft: [theme.tint, theme.primary],
    kakao: ['#fee500', '#271a11'],
    plain: ['transparent', theme.primary],
  }[kind];
  const off = busy || disabled;
  return (
    <Pressable
      onPress={onPress}
      disabled={off}
      accessibilityRole="button"
      accessibilityLabel={title}
      accessibilityState={{ disabled: !!off, busy: !!busy }}
      style={({ pressed }) => [small ? styles.smallButton : styles.button, { backgroundColor: background, opacity: disabled ? 0.45 : pressed ? 0.8 : 1 }]}>
      {busy ? <ActivityIndicator color={text} /> : <Text style={[styles.buttonText, { color: text }]}>{title}</Text>}
    </Pressable>
  );
}

export function Check({ label, checked, disabled, onChange }: { label: string; checked: boolean; disabled?: boolean; onChange: (checked: boolean) => void }) {
  const theme = useContext(Theme);
  return (
    <Pressable onPress={() => onChange(!checked)} disabled={disabled} role="checkbox" aria-checked={checked} aria-disabled={disabled} style={[styles.check, disabled ? { opacity: 0.45 } : null]}>
      <View style={[styles.checkMark, checked ? { backgroundColor: theme.primary, borderColor: theme.primary } : null]}>
        {checked ? <Text style={styles.checkText}>✓</Text> : null}
      </View>
      <Text style={styles.checkLabel}>{label}</Text>
    </Pressable>
  );
}

export function Note({ title, children }: { title: string; children?: string }) {
  const theme = useContext(Theme);
  return (
    <View style={[styles.note, { backgroundColor: theme.tint }]}>
      <Text style={[styles.noteTitle, { color: theme.primary }]}>{title}</Text>
      {children ? <Text style={styles.noteText}>{children}</Text> : null}
    </View>
  );
}

export function Failure({ children }: { children: string }) {
  return children ? <Text role="alert" accessibilityLiveRegion="assertive" style={styles.failure}>{children}</Text> : null;
}

export function Rows({ items }: { items: [string, string][] }) {
  return (
    <View style={styles.rows}>
      {items.map(([name, value], i) => (
        <View key={i} style={styles.row}>
          <Text style={styles.rowName}>{name}</Text>
          <Text style={styles.rowValue}>{value}</Text>
        </View>
      ))}
    </View>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: '#ffffff' },
  fill: { flex: 1 },
  bar: { height: 48, paddingHorizontal: 20, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', borderBottomWidth: 1, borderBottomColor: '#e4eaf2' },
  brand: { fontSize: 19, fontWeight: '800', color: color.ink },
  label: { fontSize: 13, fontWeight: '700' },
  body: { flexGrow: 1, padding: 20, width: '100%', maxWidth: 480, alignSelf: 'center' },
  titleRow: { flexDirection: 'row', alignItems: 'center', minHeight: 44 },
  back: { width: 28, height: 44, justifyContent: 'center' },
  backMark: { fontSize: 32, lineHeight: 36, color: color.ink },
  title: { flex: 1, fontSize: 22, fontWeight: '800', color: color.ink },
  subtitle: { marginTop: 6, fontSize: 14, lineHeight: 20, color: color.sub },
  track: { marginTop: 14, height: 4, borderRadius: 2 },
  content: { marginTop: 24, gap: 20 },
  footer: { marginTop: 'auto', paddingTop: 28, gap: 12 },
  fieldLabel: { marginBottom: 8, fontSize: 14, fontWeight: '600', color: color.ink },
  field: { minHeight: 50, paddingLeft: 14, paddingRight: 8, borderWidth: 1, borderRadius: 11, flexDirection: 'row', alignItems: 'center', gap: 8 },
  input: { flex: 1, minWidth: 0, paddingVertical: 12, fontSize: 16, color: color.ink, ...Platform.select({ web: { outlineStyle: 'none' as never } }) },
  hint: { marginTop: 8, fontSize: 13, fontWeight: '600' },
  button: { minHeight: 50, paddingHorizontal: 16, borderRadius: 12, alignItems: 'center', justifyContent: 'center' },
  smallButton: { minHeight: 36, minWidth: 80, paddingHorizontal: 12, borderRadius: 10, alignItems: 'center', justifyContent: 'center' },
  buttonText: { fontSize: 15, fontWeight: '700' },
  check: { minHeight: 40, flexDirection: 'row', alignItems: 'center', gap: 10 },
  checkMark: { width: 22, height: 22, borderRadius: 11, borderWidth: 1, borderColor: '#b8c4d4', alignItems: 'center', justifyContent: 'center' },
  checkText: { color: '#ffffff', fontSize: 13, fontWeight: '800' },
  checkLabel: { flex: 1, fontSize: 14, color: color.ink },
  note: { padding: 16, borderRadius: 12, gap: 6 },
  noteTitle: { fontSize: 14, fontWeight: '700' },
  noteText: { fontSize: 13, lineHeight: 19, color: color.ink },
  failure: { fontSize: 14, lineHeight: 20, fontWeight: '600', color: color.bad },
  rows: { padding: 16, borderRadius: 12, backgroundColor: '#f6f8fc', gap: 16 },
  row: { flexDirection: 'row', justifyContent: 'space-between', gap: 16 },
  rowName: { fontSize: 14, color: color.sub },
  rowValue: { flexShrink: 1, fontSize: 14, fontWeight: '700', color: color.ink, textAlign: 'right' },
});
