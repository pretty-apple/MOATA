import { ApiError, Button, color, Failure, Theme, useTask } from '@moata/shared';
import { useContext, useEffect, useState } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, Text, View } from 'react-native';

import { getPoolEstimate, getRouteEstimate, type PoolEstimate, type RouteEstimate } from './api';
import { distance, minutes, won } from './format';
import type { RideRoute } from './handoff';

const timeText = (waitSeconds?: number | null, rideSeconds?: number | null) =>
  [waitSeconds == null ? '' : `대기 ${minutes(waitSeconds)}분`, rideSeconds == null ? '' : `이동 ${minutes(rideSeconds)}분`].filter(Boolean).join(' · ') || '시간 확인 중';

type Props = { route: RideRoute; isSolo: boolean; onChoose: (isSolo: boolean) => void; onRefuse: (reason: string) => void };

/** 예상을 견주어 호출 방식을 고른다. 예상을 못 받아도 고르고 계속할 수 있고, 갈 수 없는 경로(422)일 때만 onRefuse로 알린다. */
export function RideEstimates({ route, isSolo, onChoose, onRefuse }: Props) {
  const theme = useContext(Theme);
  const [path, setPath] = useState<RouteEstimate | null>(null);
  const [pool, setPool] = useState<PoolEstimate | null>(null);
  const pathTask = useTask();
  const poolTask = useTask();

  const load = () => {
    void pathTask.run(async () => {
      try {
        setPath(await getRouteEstimate(route));
      } catch (e) {
        if (!(e instanceof ApiError && e.status === 422)) throw e;
        onRefuse(e.message);
      }
    });
    void poolTask.run(async () => setPool(await getPoolEstimate(route, 1)));
  };
  useEffect(load, []);

  const solo = path?.options.find((one) => one.mode === 'SOLO' && one.taxi_type === 'MEDIUM');
  const shared = pool?.options.find((one) => one.mode === 'EXTERNAL_POOL');
  const chosen = { borderColor: theme.primary, backgroundColor: theme.tint };
  const failure = [pathTask.error && `경로: ${pathTask.error}`, poolTask.error && `같이 타기 예상: ${poolTask.error}`].filter(Boolean).join('\n');
  return (
    <>
      {path ? <Text style={styles.path}>{distance(path.distance_meters)} · 약 {minutes(path.duration_seconds)}분</Text> : null}
      <View style={styles.top}>
        <Text accessibilityRole="header" style={styles.heading}>호출 방식</Text>
        <Text style={styles.time}>1명일 때 예상 요금</Text>
      </View>
      <View role="radiogroup" aria-label="호출 방식" style={styles.options}>
        <Pressable onPress={() => onChoose(false)} role="radio" aria-checked={!isSolo} style={[styles.option, isSolo ? null : chosen]}>
          <View style={styles.top}>
            <Text style={styles.name}>같이 타기</Text>
            <Text style={[styles.fare, isSolo ? null : { color: theme.primary }]}>{won(shared?.min_fare_estimate_krw)}{shared?.min_fare_estimate_krw == null ? '' : '~'}</Text>
          </View>
          <Text style={styles.time}>{timeText(shared?.wait_seconds, shared?.duration_seconds)}</Text>
          {shared?.max_saving_krw ? <Text style={[styles.saving, { color: theme.primary }]}>최대 {won(shared.max_saving_krw)} 절약</Text> : null}
        </Pressable>
        <Pressable onPress={() => onChoose(true)} role="radio" aria-checked={isSolo} style={[styles.option, isSolo ? chosen : null]}>
          <View style={styles.top}>
            <Text style={styles.name}>일반 호출</Text>
            <Text style={[styles.fare, isSolo ? { color: theme.primary } : null]}>{won(solo?.fare_estimate_krw ?? pool?.solo_fare_estimate_krw)}</Text>
          </View>
          <Text style={styles.time}>{timeText(solo?.wait_seconds, path?.duration_seconds)}</Text>
        </Pressable>
      </View>
      {pathTask.busy || poolTask.busy ? <ActivityIndicator accessibilityLabel="예상 요금을 불러오는 중" /> : null}
      {failure ? (
        <>
          <Failure>{failure}</Failure>
          <Text style={styles.time}>예상 요금 없이도 계속 신청할 수 있어요.</Text>
          <Button kind="soft" title="예상 요금 다시 보기" onPress={load} />
        </>
      ) : null}
    </>
  );
}

const styles = StyleSheet.create({
  options: { gap: 20 },
  path: { fontSize: 14, color: color.sub },
  heading: { fontSize: 17, fontWeight: '700', color: color.ink },
  option: { padding: 16, gap: 6, borderWidth: 1, borderColor: color.line, borderRadius: 12 },
  top: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 12 },
  name: { fontSize: 16, fontWeight: '700', color: color.ink },
  fare: { fontSize: 16, fontWeight: '800', color: color.ink },
  time: { fontSize: 13, color: color.sub },
  saving: { fontSize: 13, fontWeight: '700' },
});
