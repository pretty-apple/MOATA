import { useContext, type ReactNode } from 'react';
import { Image, Pressable, StyleSheet, View } from 'react-native';

import { Theme } from './context';
import { Icon, type IconName } from './icon';
import { color, gradient, size } from './theme';
import { Text } from './ui';

export function Heading({ title, right }: { title: string; right?: ReactNode }) {
  return (
    <View style={styles.heading}>
      <Text accessibilityRole="header" style={styles.headingText}>{title}</Text>
      {right}
    </View>
  );
}

type ChoicesProps<T> = {
  label: string; items: readonly (readonly [T, string])[]; value: T; pill?: boolean; disabled?: boolean; isOff?: (value: T) => boolean; onChange: (value: T) => void;
};

export function Choices<T extends string | number>({ label, items, value, pill, disabled, isOff, onChange }: ChoicesProps<T>) {
  return (
    <View role="radiogroup" aria-label={label} style={pill ? styles.pills : styles.boxes}>
      {items.map(([one, name]) => {
        const isOn = one === value;
        const off = disabled || !!isOff?.(one);
        return (
          <Pressable
            key={one} role="radio" aria-checked={isOn} aria-disabled={off} disabled={off} onPress={() => onChange(one)}
            style={[pill ? styles.pill : styles.box, isOn ? (pill ? styles.pillOn : styles.boxOn) : null, off ? { opacity: 0.45 } : null]}>
            {isOn && !pill && items.length < 4 ? <Icon name="check" size={17} tint={color.white} /> : null}
            <Text style={[styles.choice, isOn ? styles.choiceOn : null]}>{name}</Text>
          </Pressable>
        );
      })}
    </View>
  );
}

export function Amount({ label, value, unit, right, plain }: { label?: string; value: string; unit?: string; right?: ReactNode; plain?: boolean }) {
  const theme = useContext(Theme);
  return (
    <View style={styles.heading}>
      <View style={styles.fill}>
        {label ? <Text style={styles.amountLabel}>{label}</Text> : null}
        <Text style={[styles.amount, { color: theme.text }, plain ? styles.amountPlain : null]}>{value}{unit ? <Text style={styles.unit}>{unit}</Text> : null}</Text>
      </View>
      {right}
    </View>
  );
}

type LinkRowProps = { title: string; sub?: string; icon?: IconName; tint?: string; right?: ReactNode; disabled?: boolean; onPress?: () => void };

export function LinkRow({ title, sub, icon, tint, right, disabled, onPress }: LinkRowProps) {
  const inside = (
    <>
      {icon ? <Icon name={icon} size={22} tint={tint} /> : null}
      <View style={styles.fill}>
        <Text style={styles.linkTitle}>{title}</Text>
        {sub ? <Text style={styles.sub}>{sub}</Text> : null}
      </View>
      {typeof right === 'string' ? <Text style={styles.linkRight}>{right}</Text> : right}
      {onPress ? <Icon name="next" size={18} tint={color.faint} /> : null}
    </>
  );
  if (!onPress) return <View style={styles.link}>{inside}</View>;
  return (
    <Pressable
      onPress={onPress} disabled={disabled} accessibilityRole="button" accessibilityLabel={typeof right === 'string' ? `${title} ${right}` : title} accessibilityState={{ disabled: !!disabled }}
      style={({ pressed }) => [styles.link, disabled ? { opacity: 0.45 } : pressed ? { opacity: 0.6 } : null]}>
      {inside}
    </Pressable>
  );
}

export function Done({ text }: { text: string }) {
  return <View style={styles.done}><Icon name="checked" size={18} /><Text style={styles.doneText}>{text}</Text></View>;
}

type HeroProps = { title: string; sub?: string; value: string; unit: string; label?: string };

export function Hero({ title, sub, value, unit, label = `${title} ${value}${unit}` }: HeroProps) {
  return (
    <View style={styles.hero}>
      <View style={styles.heroText}>
        <Text accessibilityRole="header" style={styles.heroTitle}>{title}</Text>
        {sub ? <Text style={styles.heroSub}>{sub}</Text> : null}
      </View>
      <Text maxFontSizeMultiplier={1.2} accessibilityLabel={label} style={styles.heroValue}>{value}<Text maxFontSizeMultiplier={1.2} style={styles.heroUnit}> {unit}</Text></Text>
    </View>
  );
}

export function Pair({ left, even, children }: { left: ReactNode; even?: boolean; children: ReactNode }) {
  return <View style={styles.pair}><View style={even ? styles.fill : styles.pairLeft}>{left}</View><View style={styles.fill}>{children}</View></View>;
}

type PersonProps = { mark?: string; photo?: { uri: string; label: string }; title: string; sub?: string; isMe?: boolean; right?: ReactNode };

export function Person({ mark, photo, title, sub, isMe, right }: PersonProps) {
  return (
    <View style={[styles.person, photo ? styles.wrap : null]}>
      {mark ? <View style={[styles.mark, isMe ? styles.markMe : null]}><Text maxFontSizeMultiplier={1.3} style={[styles.markText, isMe ? { color: color.white } : null]}>{mark}</Text></View>
        : photo ? <Image source={{ uri: photo.uri }} accessibilityLabel={photo.label} style={styles.photo} />
          : <Image source={require('../assets/icon/person.png')} accessible={false} style={styles.mark} />}
      <View style={[styles.fill, photo ? styles.beside : null]}>
        <Text style={styles.name}>{title}</Text>
        {sub ? <Text style={styles.sub}>{sub}</Text> : null}
      </View>
      {right}
    </View>
  );
}

export function Plate({ number, about, large }: { number: string; about?: string; large?: boolean }) {
  return (
    <View style={{ gap: 8 }}>
      {about ? <View style={styles.about}><Icon name="car" /><Text style={styles.aboutText}>{about}</Text></View> : null}
      <Text style={[styles.plate, large ? styles.plateLarge : null]}>{number}</Text>
    </View>
  );
}

export type StopRow = { key: string; time?: string; label?: string; title: string; sub?: string; right?: ReactNode; isMine?: boolean };

export function Stops({ items }: { items: StopRow[] }) {
  return (
    <View>
      {items.map(({ key, time, label, title, sub, right, isMine }, i) => (
        <View key={key} style={[styles.stop, isMine ? styles.stopMine : null]}>
          {time === undefined ? null : <Text style={styles.time}>{time}</Text>}
          <View style={styles.rail}>
            <View style={[styles.wire, i === 0 ? { top: '50%' } : null, i === items.length - 1 ? { bottom: '50%' } : null]} />
            <View style={[styles.dot, isMine ? styles.dotMine : null]} />
          </View>
          <View style={[styles.fill, styles.stopText]}>
            {label ? <Text style={styles.sub}>{label}</Text> : null}
            <Text style={styles.name}>{title}</Text>
            {sub ? <Text style={styles.sub}>{sub}</Text> : null}
          </View>
          {right}
        </View>
      ))}
    </View>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1, minWidth: 0 },
  heading: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 12 },
  headingText: { flexShrink: 1, fontSize: size.lead, fontWeight: '800', color: color.ink },
  boxes: { flexDirection: 'row', flexWrap: 'wrap', gap: 9 },
  box: { flexGrow: 1, flexBasis: 56, minHeight: 46, paddingHorizontal: 8, paddingVertical: 6, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 6, borderWidth: 1, borderColor: color.border, borderRadius: 11, backgroundColor: color.white },
  boxOn: { borderColor: color.primary, backgroundColor: color.primary, backgroundImage: gradient },
  pills: { minHeight: 44, padding: 3, flexDirection: 'row', borderRadius: 22, backgroundColor: color.line },
  pill: { flex: 1, minHeight: 42, paddingHorizontal: 6, paddingVertical: 4, alignItems: 'center', justifyContent: 'center', borderRadius: 19 },
  pillOn: { backgroundColor: color.primary, backgroundImage: gradient },
  choice: { flexShrink: 1, fontSize: size.item, fontWeight: '600', textAlign: 'center', color: color.sub },
  choiceOn: { fontWeight: '800', color: color.white },
  amountLabel: { fontSize: size.item, fontWeight: '600', color: color.sub },
  amount: { fontSize: size.huge, fontWeight: '800', letterSpacing: -1 },
  amountPlain: { fontSize: size.amount, color: color.ink },
  unit: { fontSize: size.title, fontWeight: '800' },
  link: { minHeight: 52, flexDirection: 'row', alignItems: 'center', gap: 12 },
  linkTitle: { fontSize: size.body, fontWeight: '700', color: color.ink },
  linkRight: { flexShrink: 1, fontSize: size.item, fontWeight: '700', textAlign: 'right', color: color.primaryText },
  done: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  doneText: { fontSize: size.text, fontWeight: '700', color: color.primaryText },
  hero: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', columnGap: 12 },
  heroText: { flexGrow: 1, flexShrink: 1, flexBasis: 130, gap: 6 },
  heroTitle: { fontSize: size.title, fontWeight: '800', letterSpacing: -0.4, color: color.ink },
  heroSub: { fontSize: size.text, lineHeight: 20, color: color.sub },
  heroValue: { marginLeft: 'auto', fontSize: size.giant, lineHeight: 82, fontWeight: '800', letterSpacing: -2, color: color.primary },
  heroUnit: { fontSize: size.large, letterSpacing: 0 },
  pair: { flexDirection: 'row', gap: 10 },
  pairLeft: { flex: 0.5, minWidth: 108 },
  sub: { marginTop: 3, fontSize: size.note, lineHeight: 18, color: color.sub },
  person: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  mark: { width: 42, height: 42, borderRadius: 21, alignItems: 'center', justifyContent: 'center', backgroundColor: color.tint },
  wrap: { flexWrap: 'wrap' },
  beside: { minWidth: 96 },
  photo: { width: 72, height: 72, borderRadius: 36, backgroundColor: color.line },
  markMe: { backgroundColor: color.primary },
  markText: { fontSize: size.lead, fontWeight: '800', color: color.primaryText },
  name: { fontSize: size.body, fontWeight: '700', color: color.ink },
  about: { flexDirection: 'row', alignItems: 'center', gap: 9 },
  aboutText: { flexShrink: 1, fontSize: size.item, fontWeight: '500', color: color.sub },
  plate: { overflow: 'hidden', paddingHorizontal: 12, paddingVertical: 8, borderRadius: 10, fontSize: size.title, lineHeight: 30, fontWeight: '800', textAlign: 'center', color: color.white, backgroundColor: color.ink },
  plateLarge: { fontSize: size.large, lineHeight: 42 },
  stop: { minHeight: 54, marginHorizontal: -8, paddingHorizontal: 8, flexDirection: 'row', alignItems: 'center', gap: 10 },
  stopMine: { overflow: 'hidden', borderRadius: 12, backgroundColor: color.tintStrong },
  stopText: { paddingVertical: 8 },
  time: { minWidth: 38, fontSize: size.note, fontWeight: '600', color: color.sub },
  rail: { width: 14, alignSelf: 'stretch', alignItems: 'center', justifyContent: 'center' },
  wire: { position: 'absolute', top: 0, bottom: 0, width: 2, backgroundColor: color.tint },
  dot: { width: 12, height: 12, borderRadius: 6, borderWidth: 3, borderColor: color.primarySoft, backgroundColor: color.white },
  dotMine: { borderColor: color.primary },
});
