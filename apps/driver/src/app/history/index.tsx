import { Amount, Button, color, Failure, Hero, Note, Screen, size, useTask, Text } from '@moata/shared';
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
      label="운행 내역" title={found ? undefined : dayTitle(day)}
      onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))} bar={<MainBar active="내역" />}>
      {found ? (
        <>
          <Hero title={isToday ? '오늘' : dayTitle(day)} sub={isToday ? `${dayTitle(day)}\n운행 건수` : '운행 건수'} value={`${found.trip_count}`} unit="건" label={`운행 건수 ${found.trip_count}건`} />
          <View style={styles.part}><Amount plain label="총 운임" value={found.total_fare_krw.toLocaleString('ko-KR')} unit="원" /></View>
        </>
      ) : null}
      <View style={styles.days}>
        <Button small kind="soft" title="이전 날" disabled={busy} onPress={() => choose(moveDay(day, -1))} />
        <Button small kind="soft" title="다음 날" disabled={busy || isToday} onPress={() => choose(moveDay(day, 1))} />
        {isToday ? null : <Button small kind="plain" title="오늘" disabled={busy} onPress={() => choose(koreaToday())} />}
      </View>
      {found?.items.length === 0 ? <Note title="이날 끝낸 운행이 없어요." /> : null}
      {found?.items.map((trip) => (
        <Pressable
          key={trip.trip_id} accessibilityRole="button" accessibilityHint="누르면 일행별 운임을 볼 수 있어요" style={styles.trip}
          onPress={() => router.push({ pathname: '/history/[tripId]', params: { tripId: trip.trip_id } })}>
          <Text style={styles.time}>{clock(trip.started_at)}</Text>
          <View style={styles.fill}>
            <Text style={styles.name}>{routeOf(trip)}</Text>
            <Text style={styles.sub}>{trip.passenger_count}명{trip.status === 'INTERRUPTED' ? ' · 중단' : ''}</Text>
          </View>
          <Text style={styles.fare}>{won(trip.total_fare_krw)}</Text>
        </Pressable>
      ))}
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="outline" title="다시 불러오기" onPress={() => load((found?.page ?? 0) + 1)} />
        </>
      ) : busy ? (
        <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
      ) : found && found.page * found.size < found.total_count ? (
        <Button kind="outline" title="더 보기" onPress={() => load(found.page + 1)} />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  days: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  part: { paddingTop: 18, borderTopWidth: 1, borderTopColor: color.line },
  trip: { paddingVertical: 12, flexDirection: 'row', alignItems: 'center', gap: 12 },
  fill: { flex: 1, minWidth: 0, gap: 4 },
  time: { minWidth: 42, fontSize: size.body, fontWeight: '600', color: color.sub },
  name: { fontSize: size.body, fontWeight: '700', color: color.ink },
  fare: { fontSize: size.lead, fontWeight: '800', color: color.ink },
  sub: { fontSize: size.text, color: color.sub },
});
