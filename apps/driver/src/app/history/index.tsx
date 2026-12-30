import { Button, color, Failure, Note, Rows, Screen, useTask, Text } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, View } from 'react-native';

import { MainBar } from '../../features/entry/main-bar';
import { clock, listTrips, routeOf, won, type HistoryPage } from '../../features/history/api';
import { dayTitle, koreaToday, moveDay } from '../../features/history/day';

export default function History() {
  const router = useRouter();
  const [day, setDay] = useState(koreaToday);
  const [found, setFound] = useState<HistoryPage | null>(null);
  const { busy, error, run } = useTask();
  const isToday = day >= koreaToday();

  const load = (page: number) =>
    run(async () => {
      const next = await listTrips(day, page);
      setFound((old) => ({ ...next, items: page === 1 || !old ? next.items : [...old.items, ...next.items.filter((item) => !old.items.some((one) => one.trip_id === item.trip_id))] }));
    });
  useFocusEffect(useCallback(() => void load(1), [day]));
  const choose = (next: string) => {
    setFound(null);
    setDay(next);
  };

  return (
    <Screen
      label="운행 내역" title={dayTitle(day)} subtitle={isToday ? '오늘 끝낸 운행이에요.' : '이날 끝낸 운행이에요.'}
      onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))} bar={<MainBar active="내역" />}>
      <View style={styles.days}>
        <Button small kind="soft" title="이전 날" disabled={busy} onPress={() => choose(moveDay(day, -1))} />
        <Button small kind="soft" title="다음 날" disabled={busy || isToday} onPress={() => choose(moveDay(day, 1))} />
        {isToday ? null : <Button small kind="plain" title="오늘" disabled={busy} onPress={() => choose(koreaToday())} />}
      </View>
      {found ? <Rows items={[['운행 건수', `${found.trip_count}건`], ['총 운임', won(found.total_fare_krw)]]} /> : null}
      {found?.items.length === 0 ? <Note title="이날 끝낸 운행이 없어요." /> : null}
      {found?.items.map((trip) => (
        <Pressable
          key={trip.trip_id} accessibilityRole="button" accessibilityHint="누르면 일행별 운임을 볼 수 있어요" style={styles.trip}
          onPress={() => router.push({ pathname: '/history/[tripId]', params: { tripId: trip.trip_id } })}>
          <Text style={styles.sub}>{clock(trip.started_at)} · {trip.passenger_count}명{trip.status === 'INTERRUPTED' ? ' · 중단' : ''}</Text>
          <View style={styles.line}>
            <Text style={styles.name}>{routeOf(trip)}</Text>
            <Text style={styles.fare}>{won(trip.total_fare_krw)}</Text>
          </View>
        </Pressable>
      ))}
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={() => load((found?.page ?? 0) + 1)} />
        </>
      ) : busy ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : found && found.page * found.size < found.total_count ? (
        <Button kind="soft" title="더 보기" onPress={() => load(found.page + 1)} />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  days: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  trip: { paddingVertical: 14, gap: 6, borderBottomWidth: 1, borderBottomColor: color.line },
  line: { flexDirection: 'row', justifyContent: 'space-between', gap: 12 },
  name: { flex: 1, fontSize: 15, fontWeight: '600', color: color.ink },
  fare: { fontSize: 15, fontWeight: '700', color: color.ink },
  sub: { fontSize: 13, color: color.sub },
});
