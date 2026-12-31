import { Badge, Button, Failure, Note, Pair, Rows, size, Text, useLive, useSecondsLeft, useStream, color, type IconName } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useRouter } from 'expo-router';
import { useEffect, useSyncExternalStore } from 'react';
import { StyleSheet, View } from 'react-native';

import { api, useSession } from '../auth/api';
import { distanceText } from '../navigation/guide';
import { Popup } from '../navigation/popup';
import type { Duty } from '../shift/duty';
import { useDuty } from '../shift/provider';
import { createRecommendation, type RecommendationStore } from './recommendation';

const EVERY_MS = 10_000;
const stores = new WeakMap<Duty, RecommendationStore>();

function storeOf(duty: Duty): RecommendationStore {
  const made = stores.get(duty);
  if (made) return made;
  const store = createRecommendation({
    request: api.inSession(api.getSession()), now: api.clock.now, newKey: randomUUID,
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
  const decline = () => void store.reply('DECLINE');
  if (current?.status !== 'OFFERED') return null;
  const { pickup_zone, reasons, expected_people, distance_meters, drive_seconds, is_replay } = current;
  const rows: [string, string, IconName][] = [
    ...(distance_meters === null ? [] : [['거리', distanceText(distance_meters), 'pin'] as [string, string, IconName]]),
    ...(drive_seconds === null ? [] : [['이동 시간', `약 ${Math.max(1, Math.round(drive_seconds / 60))}분`, 'clock'] as [string, string, IconName]]),
    ...(expected_people === null ? [] : [['예상 승객', `${expected_people}명`, 'people'] as [string, string, IconName]]),
  ];
  return (
    <Popup visible={isFree} onClose={decline}>
      <View style={styles.top}>
        <Text style={styles.label}>AI 추천 승차장</Text>
        {is_replay ? <Badge text="시연" tone="plain" /> : null}
        <View style={styles.fill} />
        {left === null ? null : <Badge text={`${left}초 뒤 자동 거절`} />}
      </View>
      <Text accessibilityRole="header" style={styles.title}>{pickup_zone.name}</Text>
      {reasons?.length ? <Note title={reasons[0]}>{reasons.slice(1).join('\n') || undefined}</Note> : null}
      <Rows items={rows} />
      <Failure>{notice}</Failure>
      <Pair left={<Button kind="outline" title="거절" disabled={isSending} onPress={decline} />}>
        <Button title="수락" busy={isSending} disabled={left === 0} onPress={() => void accept()} />
      </Pair>
    </Popup>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1 },
  top: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  label: { fontSize: size.body, fontWeight: '800', color: color.primaryText },
  title: { fontSize: size.large, fontWeight: '800', color: color.ink },
});
