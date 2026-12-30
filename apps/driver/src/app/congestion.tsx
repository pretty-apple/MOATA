import { Button, color, Failure, Note, Screen, useTask, Text } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { api } from '../features/auth/api';
import { clock } from '../features/history/api';

type Venue = { event_venue_id: string; name: string };
type Entrance = {
  entrance_id: string; name: string; waiting_passenger_count: number | null; entering_vehicle_count: number | null
  free_bay_count: number | null; congestion_level: 'LOW' | 'MEDIUM' | 'HIGH' | null; is_closed: boolean
};
type Congestion = { measured_at: string | null; items: Entrance[] };

const LEVELS = { LOW: ['원활', '#205ff5'], MEDIUM: ['보통', '#007d70'], HIGH: ['혼잡', color.bad] } as const;
const REFRESH = 60_000; // 서버가 1분마다 다시 센다
const STALE = 5 * 60_000;
const count = (value: number | null, unit: string) => (value === null ? '모름' : `${value}${unit}`);

export default function CongestionScreen() {
  const router = useRouter();
  const [venues, setVenues] = useState<Venue[] | null>(null);
  const [venue, setVenue] = useState('');
  const [found, setFound] = useState<Congestion | null>(null);
  const { busy, error, run } = useTask();

  const load = () =>
    run(async () => {
      const list = (await api.request<{ items: Venue[] }>('GET', '/driver/event-venues')).items;
      const chosen = list.some((one) => one.event_venue_id === venue) ? venue : (list[0]?.event_venue_id ?? '');
      const next = chosen ? await api.request<Congestion>('GET', `/driver/entrances/congestion?event_venue_id=${encodeURIComponent(chosen)}`) : null;
      setVenues(list);
      setVenue(chosen);
      setFound(next);
    });
  useFocusEffect(
    useCallback(() => {
      void load();
      const timer = setInterval(() => void load(), REFRESH);
      return () => clearInterval(timer);
    }, [venue]),
  );

  const isStale = !!found?.measured_at && Date.now() - new Date(found.measured_at).getTime() > STALE;
  return (
    <Screen
      label="승차장 현황" title={venues?.find((one) => one.event_venue_id === venue)?.name ?? '진입로별 혼잡도'}
      subtitle={found ? (found.measured_at ? `${clock(found.measured_at)} 기준 · 1분마다 새로 불러와요` : '아직 잰 값이 없어요') : undefined}
      onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}
      footer={<Button kind="soft" title="새로고침" busy={busy} onPress={load} />}>
      <Failure>{error}</Failure>
      {venues && venues.length > 1 ? (
        <View style={styles.venues}>
          {venues.map((one) => (
            <Button key={one.event_venue_id} small kind={one.event_venue_id === venue ? 'primary' : 'soft'} title={one.name} disabled={busy} onPress={() => { setFound(null); setVenue(one.event_venue_id); }} />
          ))}
        </View>
      ) : null}
      {!venues && busy ? <ActivityIndicator accessibilityLabel="불러오는 중" /> : null}
      {venues?.length === 0 ? <Note title="등록된 진입로가 없어요." /> : null}
      {isStale ? <Note title="지금과 다를 수 있어요">5분 넘게 새 값이 들어오지 않았어요.</Note> : null}
      {found?.items.map((one) => {
        const [name, tone] = one.is_closed ? ['통제 중', color.bad] : one.congestion_level ? LEVELS[one.congestion_level] : ['모름', color.sub];
        return (
          <View key={one.entrance_id} style={[styles.entrance, { borderColor: tone }]}>
            <View style={styles.fill}>
              <Text style={styles.name}>{one.name}</Text>
              <Text style={styles.sub}>
                {one.is_closed ? '들어갈 수 없어요' : `대기 ${count(one.waiting_passenger_count, '명')} · 진입 ${count(one.entering_vehicle_count, '대')} · 빈 칸 ${count(one.free_bay_count, '개')}`}
              </Text>
            </View>
            <Text style={[styles.level, { color: tone }]}>{name}</Text>
          </View>
        );
      })}
    </Screen>
  );
}

const styles = StyleSheet.create({
  venues: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  entrance: { padding: 16, borderWidth: 1, borderRadius: 12, flexDirection: 'row', alignItems: 'center', gap: 12 },
  fill: { flex: 1, gap: 4 },
  name: { fontSize: 16, fontWeight: '700', color: color.ink },
  level: { fontSize: 15, fontWeight: '800' },
  sub: { fontSize: 13, color: color.sub },
});
