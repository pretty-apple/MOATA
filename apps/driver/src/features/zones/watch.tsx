import { Badge, Failure, gradient, Note, Rows, size, Text, useLive, useSecondsLeft, useStream, color, type IconName } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useRouter } from 'expo-router';
import { useEffect, useSyncExternalStore } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';

import { api, useSession } from '../auth/api';
import { distanceText } from '../navigation/guide';
import { Popup } from '../navigation/popup';
import type { Duty } from '../shift/duty';
import { useDuty } from '../shift/provider';
import { createMock } from './mock';
import { areaOf, createRecommendation, type RecommendationStore } from './recommendation';

// 서버 추천 API(#500)가 생기기 전 개발용. 켜지 않은 앱에는 가짜 추천이 뜨지 않는다
const IS_MOCK = process.env.EXPO_PUBLIC_MOCK_ZONES === '1';
const EVERY_MS = 10_000;
const stores = new WeakMap<Duty, RecommendationStore>();

function storeOf(duty: Duty): RecommendationStore {
  const made = stores.get(duty);
  if (made) return made;
  const real = api.inSession(api.getSession());
  const store = createRecommendation({
    request: IS_MOCK ? createMock(real, Date.now) : real, now: api.clock.now, newKey: randomUUID,
    canAsk: () => duty.get().current?.duty_status === 'ONLINE',
  });
  stores.set(duty, store);
  return store;
}

export function useRecommendation() {
  const { duty } = useDuty();
  const store = storeOf(duty);
  return { store, ...useSyncExternalStore(store.subscribe, store.get, store.get) };
}

export function ZoneWatch() {
  const { tokens, session } = useSession();
  return tokens ? <Watch key={session} /> : null;
}

function Watch() {
  const router = useRouter();
  const { me, current: duty } = useDuty().state;
  const { store, current, until, isMissing, isSending, notice } = useRecommendation();
  const isWaiting = duty?.duty_status === 'ONLINE';
  const isFree = isWaiting && !duty.pending_request && !duty.trip;
  const left = useSecondsLeft(api.clock, until);
  const shiftId = me?.shift?.shift_id;
  useStream('driver', api, store.onEvent);
  useLive(store, api.clock, { every: isWaiting && !isMissing ? EVERY_MS : null, deadline: null });
  useEffect(() => void store.load(), [store, shiftId, isWaiting]);
  useEffect(() => {
    if (left === 0) void store.reply('DECLINE');
  }, [store, left]);

  const accept = async () => {
    if (await store.reply('ACCEPT')) router.navigate('/zone');
  };
  if (current?.status !== 'OFFERED') return null;
  const { pickup_zone, reasons, expected_people, distance_meters, drive_seconds, is_replay } = current;
  const rows: [string, string, IconName][] = [
    ...(distance_meters === null ? [] : [['거리', distanceText(distance_meters), 'pin'] as [string, string, IconName]]),
    ...(drive_seconds === null ? [] : [['이동 시간', `약 ${Math.max(1, Math.round(drive_seconds / 60))}분`, 'clock'] as [string, string, IconName]]),
    ...(expected_people === null ? [] : [['예상 승객', `${expected_people}명`, 'people'] as [string, string, IconName]]),
  ];
  return (
    <Popup visible={isFree} onClose={() => {}}>
      <View style={styles.top}>
        <Text style={styles.label}>AI 추천 구역</Text>
        {is_replay ? <Badge text="시연" tone="plain" /> : null}
        <View style={styles.fill} />
        {left === null ? null : <Text accessibilityLabel={`남은 시간 ${left}초`} maxFontSizeMultiplier={1.2} style={styles.left}>{left}<Text maxFontSizeMultiplier={1.2} style={styles.unit}>초</Text></Text>}
      </View>
      <Text accessibilityRole="header" style={styles.title}>{areaOf(pickup_zone.name)}</Text>
      {reasons?.length ? <Note title={reasons[0]}>{reasons.slice(1).join('\n') || undefined}</Note> : null}
      <Rows items={rows} />
      <Failure>{notice}</Failure>
      <Pressable
        onPress={() => void accept()} disabled={isSending || left === 0} accessibilityRole="button" accessibilityLabel={`${areaOf(pickup_zone.name)} 추천 수락`} accessibilityState={{ busy: isSending, disabled: isSending || left === 0 }}
        style={({ pressed }) => [styles.accept, isSending || left === 0 ? { opacity: 0.45 } : pressed ? { opacity: 0.8 } : null]}>
        <Text maxFontSizeMultiplier={1.2} style={styles.acceptText}>{isSending ? '수락하는 중' : '수락하고 이동하기'}</Text>
      </Pressable>
      <Text style={styles.guide}>30초 안에 누르지 않으면 자동으로 거절되고 닫혀요.{'\n'}추천은 배차 확정이 아니에요.</Text>
    </Popup>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1 },
  top: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  label: { fontSize: size.body, fontWeight: '800', color: color.primaryText },
  left: { fontSize: size.title, fontWeight: '800', color: color.primaryText },
  unit: { fontSize: size.lead },
  accept: { minHeight: 88, borderRadius: 20, alignItems: 'center', justifyContent: 'center', backgroundColor: color.primary, backgroundImage: gradient },
  acceptText: { fontSize: size.title, fontWeight: '800', color: color.white },
  guide: { textAlign: 'center', fontSize: size.text, color: color.sub },
  title: { fontSize: size.title, fontWeight: '800', color: color.ink },
});
