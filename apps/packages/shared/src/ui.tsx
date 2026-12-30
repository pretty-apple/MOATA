import { createContext, useContext, useState, type ReactNode } from 'react';
import { ActivityIndicator, Image, KeyboardAvoidingView, Platform, Pressable, ScrollView, StyleSheet, Text as NativeText, TextInput as NativeTextInput, View, type TextInputProps, type TextProps } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { Theme } from './context';
import './fonts';
import { Icon, type IconName } from './icon';
import { color, gradient, size } from './theme';

export { Theme };

export const InField = createContext(false);

export function Text({ style, ...props }: TextProps) {
  return <NativeText {...props} style={[styles.font, style]} />;
}

export function TextInput({ style, ...props }: TextInputProps) {
  return <NativeTextInput {...props} style={[styles.font, style]} />;
}

export function Logo() {
  const { badge } = useContext(Theme);
  return (
    <View accessible accessibilityRole="image" accessibilityLabel={badge ? `모아타 ${badge}` : '모아타'} style={styles.logo}>
      <Image source={require('../assets/logo/symbol.png')} style={{ width: 25, height: 21 }} />
      <Image source={require('../assets/logo/word.png')} style={{ width: 50, height: 16 }} />
      {badge ? <Text maxFontSizeMultiplier={1.3} style={[styles.badge, styles.logoBadge]}>{badge}</Text> : null}
    </View>
  );
}

export function BackButton({ onPress }: { onPress: () => void }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel="뒤로" hitSlop={{ left: 16, right: 22 }} style={styles.back}>
      <Image source={require('../assets/logo/back.png')} style={{ width: 10, height: 17 }} />
    </Pressable>
  );
}

type BadgeProps = { text: string; tone?: 'primary' | 'bad' | 'plain' };

export function Badge({ text, tone = 'primary' }: BadgeProps) {
  const [ink, back] = { primary: [color.primaryText, color.tint], bad: [color.bad, color.badTint], plain: [color.sub, color.canvas] }[tone];
  return <Text style={[styles.badge, { color: ink, backgroundColor: back }]}>{text}</Text>;
}

type ScreenProps = { label?: string; title?: string; badge?: string; subtitle?: string; onBack?: () => void; progress?: number; footer?: ReactNode; bar?: ReactNode; children?: ReactNode };

export function Screen({ label, title, badge, subtitle, onBack, progress, footer, bar, children }: ScreenProps) {
  const theme = useContext(Theme);
  return (
    <SafeAreaView style={styles.screen}>
      <View style={styles.bar}>
        {onBack ? <BackButton onPress={onBack} /> : null}
        <View style={styles.fill}><Logo /></View>
        {label ? <Text maxFontSizeMultiplier={1.3} style={[styles.badge, { color: theme.text, backgroundColor: theme.tint }]}>{label}</Text> : null}
      </View>
      <KeyboardAvoidingView style={styles.fill} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
        <ScrollView contentContainerStyle={styles.body} keyboardShouldPersistTaps="handled">
          {title ? (
            <View style={styles.titleRow}>
              <Text accessibilityRole="header" style={styles.title}>{title}</Text>
              {badge ? <Badge text={badge} /> : null}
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
      {bar}
    </SafeAreaView>
  );
}

type FieldProps = TextInputProps & { label: string; hint?: string; ok?: boolean; icon?: IconName; right?: ReactNode };

export function Field({ label, hint, ok, icon, right, ...input }: FieldProps) {
  const theme = useContext(Theme);
  const [focused, setFocused] = useState(false);
  return (
    <View>
      <Text style={styles.fieldLabel}>{label}</Text>
      <View style={[styles.field, { backgroundColor: theme.field, borderColor: focused ? theme.primary : hint && !ok ? color.bad : theme.fieldLine }]}>
        {icon ? <Icon name={icon} size={19} tint={color.faint} /> : null}
        <TextInput
          accessibilityLabel={label}
          autoCapitalize="none"
          autoCorrect={false}
          placeholderTextColor={color.sub}
          {...input}
          onFocus={() => setFocused(true)}
          onBlur={() => setFocused(false)}
          style={styles.input}
        />
        <InField.Provider value>{right}</InField.Provider>
      </View>
      {hint ? (
        <View style={styles.hint}>
          {ok ? <Icon name="checked" size={15} /> : null}
          <Text accessibilityLiveRegion="polite" style={[styles.hintText, { color: ok ? color.ok : color.bad }]}>{hint}</Text>
        </View>
      ) : null}
    </View>
  );
}

type ButtonProps = { title: string; label?: string; onPress: () => void; kind?: 'primary' | 'soft' | 'outline' | 'danger' | 'kakao' | 'plain'; small?: boolean; icon?: IconName; busy?: boolean; disabled?: boolean };

export function Button({ title, label = title, onPress, kind = 'primary', small, icon, busy, disabled }: ButtonProps) {
  const theme = useContext(Theme);
  const inField = useContext(InField);
  const [background, text] = {
    primary: [theme.primary, color.white],
    soft: [theme.tint, theme.text],
    outline: [color.white, color.ink],
    danger: [color.bad, color.white],
    kakao: [color.kakao, color.ink],
    plain: ['transparent', theme.text],
  }[kind];
  const off = busy || disabled;
  return (
    <Pressable
      onPress={onPress}
      disabled={off}
      accessibilityRole="button"
      accessibilityLabel={label}
      accessibilityState={{ disabled: !!off, busy: !!busy }}
      hitSlop={small && inField ? 7 : undefined}
      needsOffscreenAlphaCompositing={!!disabled}
      style={({ pressed }) => [
        small ? (inField ? styles.fieldButton : styles.smallButton) : styles.button, { backgroundColor: background, opacity: disabled ? 0.45 : pressed ? 0.8 : 1 },
        kind === 'primary' ? styles.gradient : null, kind === 'primary' && !small ? styles.shadow : null, kind === 'outline' ? styles.outline : null,
      ]}>
      {icon && !busy ? <Icon name={icon} size={18} tint={text} /> : null}
      {busy ? <ActivityIndicator color={text} /> : <Text style={[small ? (inField ? styles.fieldButtonText : styles.smallButtonText) : kind === 'primary' || kind === 'danger' ? styles.mainButtonText : styles.buttonText, { color: text }]}>{title}</Text>}
    </Pressable>
  );
}

export function Check({ label, checked, disabled, onChange }: { label: string; checked: boolean; disabled?: boolean; onChange: (checked: boolean) => void }) {
  const theme = useContext(Theme);
  return (
    <Pressable onPress={() => onChange(!checked)} disabled={disabled} role="checkbox" aria-checked={checked} aria-disabled={disabled} style={[styles.check, disabled ? { opacity: 0.45 } : null]}>
      <View style={[styles.checkMark, checked ? { backgroundColor: theme.primary, borderColor: theme.primary } : null]}>
        {checked ? <Icon name="check" size={13} tint={color.white} /> : null}
      </View>
      <Text style={styles.checkLabel}>{label}</Text>
    </Pressable>
  );
}

export function Note({ title, tone, children }: { title: string; tone?: 'bad'; children?: string }) {
  const theme = useContext(Theme);
  return (
    <View style={styles.note}>
      <Icon name={tone ? 'warn' : 'info'} tint={tone && color.bad} />
      <View style={styles.noteBody}>
        <Text style={[styles.noteTitle, { color: tone ? color.bad : theme.text }]}>{title}</Text>
        {children ? <Text style={styles.noteText}>{children}</Text> : null}
      </View>
    </View>
  );
}

export function Failure({ children }: { children: string }) {
  return children ? <Text role="alert" accessibilityLiveRegion="assertive" style={styles.failure}>{children}</Text> : null;
}

export function Rows({ items }: { items: [string, string, IconName?][] }) {
  return (
    <View style={styles.rows}>
      {items.map(([name, value, icon], i) => (
        <View key={i} style={styles.row}>
          {icon ? <Icon name={icon} /> : null}
          <Text style={styles.rowName}>{name}</Text>
          <Text style={styles.rowValue}>{value}</Text>
        </View>
      ))}
    </View>
  );
}

const styles = StyleSheet.create({
  font: { fontFamily: Platform.OS === 'web' ? 'SUIT, system-ui, sans-serif' : 'SUIT', letterSpacing: -0.2 },
  screen: { flex: 1, backgroundColor: color.white },
  fill: { flex: 1 },
  bar: { minHeight: 48, paddingHorizontal: 16, flexDirection: 'row', alignItems: 'center', gap: 8 },
  logo: { flexDirection: 'row', alignItems: 'center', gap: 7 },
  badge: { overflow: 'hidden', alignSelf: 'center', paddingVertical: 5, paddingHorizontal: 12, borderRadius: 14, fontSize: size.note, lineHeight: 18, fontWeight: '700' },
  logoBadge: { paddingVertical: 3, paddingHorizontal: 9, color: color.primaryText, backgroundColor: color.tint },
  body: { flexGrow: 1, padding: 20, width: '100%', maxWidth: 480, alignSelf: 'center' },
  titleRow: { flexDirection: 'row', alignItems: 'center', gap: 12, minHeight: 44 },
  back: { width: 14, height: 44, justifyContent: 'center' },
  title: { flex: 1, fontSize: size.title, fontWeight: '800', letterSpacing: -0.4, color: color.ink },
  subtitle: { marginTop: 6, fontSize: size.text, lineHeight: 20, color: color.sub },
  track: { marginTop: 14, height: 4, borderRadius: 2 },
  content: { marginTop: 24, gap: 20 },
  footer: { marginTop: 'auto', paddingTop: 28, gap: 12 },
  fieldLabel: { marginBottom: 7, fontSize: size.text, fontWeight: '700', color: color.ink },
  field: { minHeight: 48, paddingLeft: 14, paddingRight: 8, borderWidth: 1, borderRadius: 12, flexDirection: 'row', alignItems: 'center', gap: 8 },
  input: { flex: 1, minWidth: 0, paddingVertical: 12, fontSize: size.item, fontWeight: '600', color: color.ink, ...Platform.select({ web: { outlineStyle: 'none' as never } }) },
  hint: { marginTop: 8, flexDirection: 'row', alignItems: 'center', gap: 6 },
  hintText: { flexShrink: 1, fontSize: size.note, fontWeight: '600' },
  button: { minHeight: 62, paddingHorizontal: 16, paddingVertical: 8, borderRadius: 16, flexDirection: 'row', gap: 8, alignItems: 'center', justifyContent: 'center' },
  smallButton: { minHeight: 48, minWidth: 80, paddingHorizontal: 14, paddingVertical: 6, borderRadius: 13, alignItems: 'center', justifyContent: 'center' },
  fieldButton: { minHeight: 34, paddingHorizontal: 12, paddingVertical: 6, borderRadius: 9, alignItems: 'center', justifyContent: 'center' },
  gradient: { backgroundImage: gradient },
  shadow: { boxShadow: '0px 5px 14px #5B45C24D' },
  outline: { borderWidth: 1.4, borderColor: color.border },
  mainButtonText: { flexShrink: 1, fontSize: size.title, fontWeight: '800', letterSpacing: -0.3, textAlign: 'center' },
  buttonText: { flexShrink: 1, fontSize: size.lead, fontWeight: '800', textAlign: 'center' },
  smallButtonText: { fontSize: size.body, fontWeight: '500', textAlign: 'center' },
  fieldButtonText: { fontSize: size.note, fontWeight: '800', textAlign: 'center' },
  check: { minHeight: 40, flexDirection: 'row', alignItems: 'center', gap: 10 },
  checkMark: { width: 22, height: 22, borderRadius: 11, borderWidth: 1, borderColor: color.faint, alignItems: 'center', justifyContent: 'center' },
  checkLabel: { flex: 1, fontSize: size.item, fontWeight: '600', color: color.ink },
  note: { paddingTop: 18, borderTopWidth: 1, borderTopColor: color.line, flexDirection: 'row', gap: 10 },
  noteBody: { flex: 1, minWidth: 0, gap: 4 },
  noteTitle: { fontSize: size.item, lineHeight: 20, fontWeight: '700' },
  noteText: { fontSize: size.note, lineHeight: 19, color: color.sub },
  failure: { fontSize: size.text, lineHeight: 20, fontWeight: '600', color: color.bad },
  rows: { paddingTop: 18, borderTopWidth: 1, borderTopColor: color.line, gap: 12 },
  row: { flexDirection: 'row', alignItems: 'center', gap: 9 },
  rowName: { flexShrink: 1, fontSize: size.item, color: color.sub },
  rowValue: { flex: 1, minWidth: '45%', fontSize: size.item, fontWeight: '700', color: color.ink, textAlign: 'right' },
});
