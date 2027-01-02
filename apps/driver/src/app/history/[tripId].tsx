import { Amount, Button, color, Failure, Heading, Hero, LinkRow, Note, Screen, size, useTask, Text } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { MainBar } from '../../features/entry/main-bar';
import { clock, getFares, routeOf, won, type TripFares } from '../../features/history/api';
import { minutesOf } from '../../features/history/day';

export default function Fares() {
  const router = useRouter();
  const { tripId } = useLocalSearchParams<{ tripId: string }>();
  const [trip, setTrip] = useState<TripFares | null>(null);
  const { busy, error, run } = useTask();
  const load = () => run(async () => setTrip(await getFares(tripId)));
  useFocusEffect(useCallback(() => void load(), [tripId]));

  const isOver = trip?.trip_status === 'COMPLETED' || trip?.trip_status === 'INTERRUPTED';
  const collects = trip?.parties.some((party) => party.payment_type === 'ON_SITE');
  const minutes = trip && minutesOf(trip.started_at, trip.ended_at);
  const when = trip ? `${trip.is_settled ? '' : `${trip.trip_no}\n`}${trip.started_at ? new Date(trip.started_at).toLocaleDateString('ko-KR') : ''}\n${clock(trip.started_at)} ~ ${clock(trip.ended_at)}` : '';
  return (
    <Screen
      label="운행 상세" title={trip ? undefined : '일행별 운임'} onBack={() => (router.canGoBack() ? router.back() : router.replace('/history'))} bar={<MainBar active="내역" />}>
      {trip ? (
        <Hero title={routeOf(trip)} sub={when} value={minutes === null ? '-' : `${minutes}`} unit="분" label={`운행 시간 ${minutes === null ? '확인 중' : `${minutes}분`}`} />
      ) : null}
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="outline" title="다시 불러오기" onPress={load} />
        </>
      ) : null}
      {!trip && busy ? <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" /> : null}
      {trip && !trip.is_settled ? (
        <>
          <Note title={isOver ? '요금을 정산하고 있어요' : '아직 운행 중이에요'}>운행이 끝나고 정산하면 일행별 운임이 보여요.</Note>
          <Button kind="outline" title="새로고침" busy={busy} onPress={load} />
        </>
      ) : null}
      {trip?.is_settled ? (
        <>
          <View style={styles.part}>
            <Amount plain label="이번 운행 총 운임" value={trip.total_fare_krw.toLocaleString('ko-KR')} unit="원" right={<Text style={styles.sub}>{trip.trip_no}</Text>} />
          </View>
          <View style={styles.part}>
            <Heading title="일행별 운임" />
            {trip.parties.map((party, i) => (
              <View key={party.call_id} style={styles.party}>
                <Text style={styles.name}>일행 {i + 1} · {party.headcount}명{party.payment_type === 'ON_SITE' ? ' · 현장 결제' : ''}</Text>
                <Text style={styles.fare}>{won(party.fare_krw)}</Text>
              </View>
            ))}
          </View>
          <View style={styles.part}><LinkRow icon="people" title={`탑승한 승객 ${trip.passenger_count}명`} /></View>
          {collects ? (
            <Note title="현장 결제 일행이 있어요">현장 결제로 표시된 일행의 운임은 기사님이 직접 받아요. 나머지는 승객이 앱에서 결제해요.</Note>
          ) : (
            <Note title="승객은 앱에서 따로 결제해요">승객이 결제를 다시 시도하는 중이어도 이 운행은 끝난 상태예요.</Note>
          )}
        </>
      ) : null}
      {trip ? <Button kind="plain" title="차에서 물건을 찾았어요" onPress={() => router.push({ pathname: '/found-items', params: { tripId } })} /> : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  part: { paddingTop: 18, gap: 14, borderTopWidth: 1, borderTopColor: color.line },
  party: { flexDirection: 'row', justifyContent: 'space-between', gap: 12 },
  name: { flexShrink: 1, fontSize: size.body, fontWeight: '500', color: color.sub },
  fare: { fontSize: size.lead, fontWeight: '700', color: color.ink },
  sub: { fontSize: size.text, fontWeight: '600', color: color.sub },
});
