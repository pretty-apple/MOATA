import { Button, color, Failure, Note, Screen, Theme, useTask } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useContext, useState } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, Text, View } from 'react-native';

import { listPickupZones, listZoneEstimates, messageOf } from '../../features/ride-request/api';
import { koreanTime } from '../../features/ride-request/format';
import { conditionsHref, PATHS, readIsSolo, readRideRoute, soloHref, type PickupZone, type RideRoute } from '../../features/ride-request/handoff';
import { RestartRide } from '../../features/ride-request/restart';
import { ZoneCard } from '../../features/ride-request/zone-card';
import { chooseZone, type Zone, type ZoneEstimate, type ZoneTime } from '../../features/ride-request/zones';

const TIMES: [ZoneTime, string][] = [['now', '실시간'], ['in5', '5분 뒤'], ['in10', '10분 뒤']];
type Board = { measuredAt: string | null; zones: Zone[]; estimates: ZoneEstimate[]; recommendedId: string | null };

/** P03 실시간 승차장 비교 */
export default function PickupZoneScreen() {
  const params = useLocalSearchParams();
  const route = readRideRoute(params);
  const isSolo = readIsSolo(params);
  return route ? <PickupZones key={JSON.stringify([route, isSolo])} route={route} isSolo={isSolo} /> : <RestartRide />;
}

function PickupZones({ route, isSolo }: { route: RideRoute; isSolo: boolean }) {
  const router = useRouter();
  const theme = useContext(Theme);
  const [board, setBoard] = useState<Board | null>(null);
  const [chosenId, setChosenId] = useState<string | null>(null);
  const [time, setTime] = useState<ZoneTime>('now');
  const [estimateFailure, setEstimateFailure] = useState('');
  const { busy, error, run } = useTask();

  const load = () =>
    run(async () => {
      // 걷는 시간을 못 받아도 승차장은 고를 수 있다
      const [status, estimated] = await Promise.allSettled([listPickupZones(), listZoneEstimates(route.origin)]);
      if (status.status === 'rejected') throw status.reason;
      const { measured_at: measuredAt, zones } = status.value;
      const { items: estimates, recommended_zone_id: recommendedId } = estimated.status === 'fulfilled' ? estimated.value : { items: [], recommended_zone_id: null };
      setEstimateFailure(estimated.status === 'rejected' ? messageOf(estimated.reason) : '');
      setBoard({ measuredAt, zones, estimates, recommendedId });
      setChosenId((old) => chooseZone(old, zones, recommendedId));
    });
  useFocusEffect(useCallback(() => void load(), []));

  const chosen = board?.zones.find((zone) => zone.pickup_zone_id === chosenId);
  const canChoose = !!board?.zones.some((zone) => !zone.is_closed);
  const go = (pickupZone: PickupZone | null) => router.push((isSolo ? soloHref : conditionsHref)({ ...route, pickupZone }));

  return (
    <Screen
      title="승차장 선택" subtitle={`${route.origin.name}에서 ${route.destination.name}까지`} onBack={() => (router.canGoBack() ? router.back() : router.replace(PATHS.route))}
      footer={
        canChoose ? (
          <Button
            title={chosen ? `${chosen.name.split(' · ')[0]}에서 타기` : '승차장을 골라 주세요'} disabled={!chosen}
            onPress={() => chosen && go({ pickupZoneId: chosen.pickup_zone_id, pickupZoneName: chosen.name })}
          />
        ) : busy ? null : (
          <Button title="승차장을 정하지 않고 계속" onPress={() => go(null)} />
        )
      }>
      <View style={styles.tabs} role="tablist">
        {TIMES.map(([value, name]) => (
          <Pressable key={value} onPress={() => setTime(value)} role="tab" aria-selected={time === value} style={[styles.tab, time === value ? styles.tabOn : null]}>
            <Text style={[styles.tabText, time === value ? { color: theme.primary } : null]}>{name}</Text>
          </Pressable>
        ))}
      </View>
      <View style={styles.status}>
        <Text style={styles.measured}>{board?.measuredAt ? `${koreanTime(board.measuredAt)} 기준` : ''}</Text>
        <Button small kind="plain" title="새로 고침" busy={busy} onPress={load} />
      </View>
      <Failure>{error}</Failure>
      {estimateFailure ? <Note title="걷는 시간과 추천을 볼 수 없어요">{estimateFailure}</Note> : null}
      {board?.zones.length === 0 ? <Note title="지금 볼 수 있는 승차장이 없어요." /> : null}
      {board && board.zones.length > 0 && !canChoose ? <Note title="지금은 모든 승차장이 통제 중이에요." /> : null}
      <View role="radiogroup" style={styles.zones}>
        {board?.zones.map((zone) => (
          <ZoneCard
            key={zone.pickup_zone_id} zone={zone} estimates={board.estimates} time={time} isChosen={zone.pickup_zone_id === chosenId}
            isRecommended={time === 'now' && zone.pickup_zone_id === board.recommendedId} onChoose={() => setChosenId(zone.pickup_zone_id)}
          />
        ))}
      </View>
      {time === 'now' || !canChoose ? null : <Text style={styles.measured}>예측이라 실제와 다를 수 있어요. 승차 칸이 확보되지는 않아요.</Text>}
      {busy && !board ? <ActivityIndicator accessibilityLabel="승차장을 불러오는 중" /> : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  tabs: { flexDirection: 'row', padding: 4, borderRadius: 12, backgroundColor: '#f1f4f9' },
  tab: { flex: 1, minHeight: 40, alignItems: 'center', justifyContent: 'center', borderRadius: 9 },
  tabOn: { backgroundColor: '#ffffff' },
  tabText: { fontSize: 14, fontWeight: '700', color: color.sub },
  status: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  measured: { fontSize: 13, color: color.sub },
  zones: { gap: 12 },
});
