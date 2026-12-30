import { Button, color, Failure, Note, Rows, Screen, Theme, useTask } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useContext, useState } from 'react';
import { ActivityIndicator, StyleSheet, Text, View } from 'react-native';

import { clock, getFares, routeOf, won, type TripFares } from '../../features/history/api';

export default function Fares() {
  const router = useRouter();
  const theme = useContext(Theme);
  const { tripId } = useLocalSearchParams<{ tripId: string }>();
  const [trip, setTrip] = useState<TripFares | null>(null);
  const { busy, error, run } = useTask();
  const load = () => run(async () => setTrip(await getFares(tripId)));
  useFocusEffect(useCallback(() => void load(), [tripId]));

  const isOver = trip?.trip_status === 'COMPLETED' || trip?.trip_status === 'INTERRUPTED';
  const collects = trip?.parties.some((party) => party.payment_type === 'ON_SITE');
  return (
    <Screen
      label="운행 상세" title={trip ? routeOf(trip) : '일행별 운임'} onBack={() => (router.canGoBack() ? router.back() : router.replace('/history'))}
      subtitle={trip ? `${trip.trip_no} · ${trip.started_at ? new Date(trip.started_at).toLocaleDateString('ko-KR') : ''} ${clock(trip.started_at)} ~ ${clock(trip.ended_at)}` : undefined}>
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={load} />
        </>
      ) : null}
      {!trip && busy ? <ActivityIndicator accessibilityLabel="불러오는 중" /> : null}
      {trip && !trip.is_settled ? (
        <>
          <Note title={isOver ? '요금을 정산하고 있어요' : '아직 운행 중이에요'}>운행이 끝나고 정산하면 일행별 운임이 보여요.</Note>
          <Button kind="soft" title="새로고침" busy={busy} onPress={load} />
        </>
      ) : null}
      {trip?.is_settled ? (
        <>
          <View style={[styles.total, { backgroundColor: theme.tint }]}>
            <Text style={[styles.sub, { color: theme.primary }]}>이번 운행 총 운임</Text>
            <Text style={styles.amount}>{won(trip.total_fare_krw)}</Text>
          </View>
          <Text accessibilityRole="header" style={styles.heading}>일행별 운임</Text>
          <Rows items={trip.parties.map((party, i) => [`일행 ${i + 1} · ${party.headcount}명${party.payment_type === 'ON_SITE' ? ' · 현장 결제' : ''}`, won(party.fare_krw)])} />
          <Rows items={[['탑승한 승객', `${trip.passenger_count}명`]]} />
          {collects ? (
            <Note title="현장 결제 일행이 있어요">현장 결제로 표시된 일행의 운임은 기사님이 직접 받아요. 나머지는 승객이 앱에서 결제해요.</Note>
          ) : (
            <Note title="승객은 앱에서 따로 결제해요">승객이 결제를 다시 시도하는 중이어도 이 운행은 끝난 상태예요.</Note>
          )}
        </>
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  total: { padding: 16, borderRadius: 12, gap: 4 },
  amount: { fontSize: 26, fontWeight: '800', color: color.ink },
  heading: { fontSize: 16, fontWeight: '700', color: color.ink },
  sub: { fontSize: 13, fontWeight: '700' },
});
