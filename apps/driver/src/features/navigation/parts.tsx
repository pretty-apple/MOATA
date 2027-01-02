import { BackButton, Badge, color, Logo, size, Text } from '@moata/shared';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { PanResponder, Platform, ScrollView, StyleSheet, View, type PanResponderCallbacks, type ViewStyle } from 'react-native';

import { SHEET_OVERLAP } from './map-props';
import { heightOf, type Drag } from './sheet';

const HANDLE = 36;
const STEP = 90;
const BODY_BOTTOM = 12;
const TAP = 5;
const KOREA_MS = 9 * 3600_000;
export const clock = (ms: number) => new Date(ms + KOREA_MS).toISOString().slice(11, 16);

export function TopBar({ title, onBack }: { title: string; onBack: () => void }) {
  return (
    <View style={styles.bar}>
      <BackButton onPress={onBack} />
      <View style={styles.fill}><Logo /></View>
      <Badge text={title} />
    </View>
  );
}

export function Heading({ title, subtitle, label }: { title: string; subtitle: string; label?: string }) {
  return (
    <View style={styles.heading}>
      {label ? <Text style={styles.label}>{label}</Text> : null}
      <Text accessibilityRole="header" style={styles.title}>{title}</Text>
      <Text style={styles.subtitle}>{subtitle}</Text>
    </View>
  );
}

export function Stats({ items }: { items: [string, string][] }) {
  return (
    <View style={styles.stats}>
      {items.map(([name, value], i) => (
        <View key={name} accessible accessibilityLabel={`${name} ${value}`} style={styles.stat}>
          <Text style={styles.statName}>{name}</Text>
          <Text maxFontSizeMultiplier={1.3} style={[styles.statValue, i === items.length - 1 ? { color: color.primaryText } : null]}>{value}</Text>
        </View>
      ))}
    </View>
  );
}

export function Distance({ text }: { text: string }) {
  const [, value, unit] = /^([\d.]+)(\D+)$/.exec(text) ?? ['', text, ''];
  return (
    <Text maxFontSizeMultiplier={1.2} accessibilityLabel={`남은 거리 ${text}`} style={styles.distance}>{value}<Text maxFontSizeMultiplier={1.2} style={styles.unit}> {unit}</Text></Text>
  );
}

export function StopCard({ passenger, code, name, count, order }: { passenger: string; code: string; name: string; count: number; order: number }) {
  return (
    <View style={styles.card}>
      <View style={styles.order}><Text maxFontSizeMultiplier={1.3} style={styles.orderText}>{order}</Text></View>
      <View style={[styles.fill, { gap: 3 }]}>
        <Text style={styles.cardTitle}>{passenger} · {code}</Text>
        <Text style={styles.cardName}>{name}</Text>
      </View>
      <Text style={styles.cardRight}>{count}명 하차</Text>
    </View>
  );
}

export function Progress({ value }: { value: number }) {
  return <View style={styles.track}><View style={[styles.done, { width: `${value * 100}%` }]} /></View>;
}

type SheetProps = { summary?: ReactNode; compact?: boolean; fit?: number; children?: ReactNode; footer: ReactNode };

/**
 * 시트 어디를 잡고 끌어도 손을 따라오고, 놓은 높이에 그대로 멈춘다. 크기를 바꿔도 내용은 바뀌지 않는다.
 * 끌기 전에는 `compact`면 `summary`까지만, 아니면 전부 보인다. `fit`이 바뀌면 끌어 둔 높이를 버린다.
 */
export function Sheet({ summary, compact = false, fit = 0, children, footer }: SheetProps) {
  const [height, setHeight] = useState<number | null>(null);
  const [sizes, setSizes] = useState({ summary: 0, footer: 0 });
  const seen = useRef({ sheet: 0, body: 0, footer: 0, scrolled: 0 });
  const resize = (part: keyof typeof sizes, tall: number) => setSizes((old) => (old[part] === tall ? old : { ...old, [part]: tall }));
  useEffect(() => setHeight(null), [fit]);
  const short = compact && sizes.summary && sizes.footer ? HANDLE + sizes.summary + BODY_BOTTOM + sizes.footer : null;
  const fixed = height ?? short;
  const [{ handle, body, step }] = useState(() => {
    let drag: Drag | null = null;
    let missed = 0; // 끌기로 알아채기 전에 움직인 거리
    const begin = () => {
      const { sheet, footer: bottom } = seen.current;
      drag = { from: sheet, least: HANDLE + bottom };
    };
    const move = (dy: number) => {
      if (!drag) return;
      setHeight(heightOf(drag, dy));
    };
    const end = (dy: number) => {
      drag = null;
      setHeight((kept) => (kept === null ? null : seen.current.sheet));
      if (Math.abs(dy) > TAP) skipClick();
    };
    const responder = (config: PanResponderCallbacks) => PanResponder.create({
      ...config,
      onPanResponderGrant: () => {
        begin();
        if (missed) move(missed);
      },
      onPanResponderMove: (_, { dy }) => move(missed + dy),
      onPanResponderRelease: (_, { dy }) => end(missed + dy),
      onPanResponderTerminate: (_, { dy }) => end(missed + dy),
      onPanResponderTerminationRequest: () => false,
    });
    return {
      handle: responder({
        onStartShouldSetPanResponderCapture: () => {
          missed = 0;
          return true;
        },
      }),
      body: responder({
        // 내용이 다 안 보이면 위로 끌 때는 스크롤하고, 맨 위에서 아래로 끌 때만 시트를 줄인다
        onMoveShouldSetPanResponderCapture: (_, { dx, dy }) => {
          const { sheet, body: content, footer: bottom, scrolled } = seen.current;
          if (Math.abs(dy) <= TAP || Math.abs(dy) < Math.abs(dx)) return false;
          if (Platform.OS !== 'web' && (dy > 0 ? scrolled > 0 : content > sheet - HANDLE - bottom + 1)) return false;
          missed = dy;
          return true;
        },
      }),
      step: (dy: number) => {
        begin();
        move(dy);
        drag = null; // 아직 새 높이로 그려지지 않아 잰 높이를 쓰는 end를 부르지 않는다
      },
    };
  });
  return (
    <View onLayout={({ nativeEvent }) => void (seen.current.sheet = nativeEvent.layout.height)} style={[styles.sheet, fixed === null ? null : { height: fixed }]}>
      <View
        {...handle.panHandlers} accessible accessibilityRole="adjustable" accessibilityLabel="시트 크기" accessibilityHint="위아래로 끌어 크기를 바꿀 수 있어요"
        accessibilityActions={[{ name: 'increment', label: '늘리기' }, { name: 'decrement', label: '줄이기' }]}
        onAccessibilityAction={({ nativeEvent }) => step(nativeEvent.actionName === 'increment' ? -STEP : STEP)} style={styles.handleArea}>
        <View style={styles.handle} />
      </View>
      <View {...body.panHandlers} style={fixed === null ? styles.scroll : styles.stretch}>
        <ScrollView
          bounces={false} overScrollMode="never" scrollEventThrottle={16} onScroll={({ nativeEvent }) => void (seen.current.scrolled = nativeEvent.contentOffset.y)}
          style={fixed === null ? styles.scroll : styles.stretch} contentContainerStyle={styles.body} onContentSizeChange={(_, content) => void (seen.current.body = content)}>
          {summary ? <View onLayout={({ nativeEvent }) => resize('summary', nativeEvent.layout.height)} style={styles.summary}>{summary}</View> : null}
          {children}
        </ScrollView>
      </View>
      <View
        onLayout={({ nativeEvent }) => {
          seen.current.footer = nativeEvent.layout.height;
          resize('footer', nativeEvent.layout.height);
          setHeight((kept) => (kept === null ? null : Math.max(kept, HANDLE + nativeEvent.layout.height)));
        }}
        style={styles.footer}>
        {footer}
      </View>
    </View>
  );
}

/** 웹은 끌고 손을 떼도 그 자리의 버튼을 누른 것으로 본다. 그 한 번을 버린다. */
function skipClick() {
  if (Platform.OS !== 'web') return;
  const stop = (event: Event) => {
    event.stopPropagation();
    event.preventDefault();
  };
  window.addEventListener('click', stop, { capture: true, once: true });
  setTimeout(() => window.removeEventListener('click', stop, { capture: true }), 50);
}

const styles = StyleSheet.create({
  fill: { flex: 1, minWidth: 0 },
  bar: { minHeight: 48, paddingHorizontal: 16, flexDirection: 'row', alignItems: 'center', gap: 8, backgroundColor: color.white },
  heading: { gap: 5 },
  label: { fontSize: size.body, fontWeight: '800', color: color.primaryText },
  title: { fontSize: size.title, lineHeight: 30, fontWeight: '800', letterSpacing: -0.4, color: color.ink },
  subtitle: { fontSize: size.text, lineHeight: 21, color: color.sub },
  stats: { flexDirection: 'row', gap: 12 },
  stat: { flex: 1, gap: 4 },
  statName: { fontSize: size.text, fontWeight: '500', color: color.sub },
  statValue: { fontSize: size.title, fontWeight: '800', color: color.ink },
  distance: { fontSize: size.giant, lineHeight: 82, fontWeight: '800', letterSpacing: -2, color: color.primary },
  unit: { fontSize: size.title, letterSpacing: 0 },
  card: { marginHorizontal: -8, padding: 8, flexDirection: 'row', alignItems: 'center', gap: 13, borderRadius: 14, backgroundColor: color.tintStrong },
  order: { width: 46, height: 46, borderRadius: 14, alignItems: 'center', justifyContent: 'center', backgroundColor: color.primary },
  orderText: { fontSize: size.lead, fontWeight: '800', color: color.white },
  cardTitle: { fontSize: size.lead, fontWeight: '700', color: color.ink },
  cardName: { fontSize: size.text, fontWeight: '500', color: color.sub },
  cardRight: { fontSize: size.lead, fontWeight: '800', color: color.primaryText },
  track: { height: 8, borderRadius: 4, overflow: 'hidden', backgroundColor: color.tint },
  done: { height: 8, borderRadius: 4, backgroundColor: color.primary },
  sheet: { flexShrink: 1, marginTop: -SHEET_OVERLAP, borderTopLeftRadius: 24, borderTopRightRadius: 24, backgroundColor: color.white, userSelect: 'none' } as ViewStyle,
  // 안드로이드에서는 flex: 1로 바꾸면 내용이 줄지 않아 아래 버튼이 화면 밖으로 밀린다. 세 값을 함께 적는다
  scroll: { flexGrow: 0, flexShrink: 1, flexBasis: 'auto' },
  stretch: { flexGrow: 1, flexShrink: 1, flexBasis: 0 },
  body: { paddingHorizontal: 20, paddingBottom: BODY_BOTTOM, gap: 14 },
  summary: { gap: 14 },
  footer: { paddingHorizontal: 16, paddingBottom: 12, gap: 8 },
  handleArea: { height: HANDLE, alignItems: 'center', justifyContent: 'center', touchAction: 'none', cursor: 'pointer' } as ViewStyle,
  handle: { width: 44, height: 5, borderRadius: 2, backgroundColor: color.border },
});
