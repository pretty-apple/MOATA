import { Amount, ApiError, Button, color, Failure, size, useTask, Text } from '@moata/shared';
import { useEffect, useRef, useState } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { getPoolEstimate, getRouteEstimate, type PoolEstimate, type RouteEstimate } from './api';
import { distance, minutes, won } from './format';
import type { RideKind, RideRoute } from './handoff';

const timeText = (waitSeconds?: number | null, rideSeconds?: number | null) =>
  [waitSeconds == null ? '' : `대기 ${minutes(waitSeconds)}분`, rideSeconds == null ? '' : `이동 ${minutes(rideSeconds)}분`].filter(Boolean).join(' · ') || '시간 확인 중';

type Props = { route: RideRoute; kind: RideKind; onRefuse: (reason: string) => void; onPath: (polyline: string) => void };

/** 고른 방식의 예상. 못 받아도 계속 신청할 수 있고, 갈 수 없는 경로(422)일 때만 onRefuse로 알린다. 예약은 탈 시각에 따라 달라 요금을 여기서 보이지 않는다. */
export function RideEstimates({ route, kind, onRefuse, onPath }: Props) {
  const [path, setPath] = useState<RouteEstimate | null>(null);
  const [pool, setPool] = useState<PoolEstimate | null>(null);
  const pathTask = useTask();
  const poolTask = useTask();

  const isShown = useRef(false);

  const load = () => {
    void pathTask.run(async () => {
      try {
        const found = await getRouteEstimate(route);
        if (!isShown.current) return;
        setPath(found);
        onPath(found.polyline);
      } catch (e) {
        if (!(e instanceof ApiError && e.status === 422)) throw e;
        if (isShown.current) onRefuse(e.message);
      }
    });
    void poolTask.run(async () => setPool(await getPoolEstimate(route, 1)));
  };
  useEffect(() => {
    isShown.current = true;
    load();
    return () => {
      isShown.current = false;
    };
  }, []);

  const solo = path?.options.find((one) => one.mode === 'SOLO' && one.taxi_type === 'MEDIUM');
  const shared = pool?.options.find((one) => one.mode === 'EXTERNAL_POOL');
  const isSolo = kind === 'SOLO';
  const fare = isSolo ? (solo?.fare_estimate_krw ?? pool?.solo_fare_estimate_krw) : shared?.min_fare_estimate_krw;
  const task = isSolo ? pathTask : poolTask;
  const poolError = kind === 'PARTY' ? poolTask.error : '';
  const error = poolError || pathTask.error;
  const missing = isSolo || poolError ? '예상 요금' : '경로';
  return (
    <>
      {path ? <Text style={styles.sub}>{`${distance(path.distance_meters)} · 약 ${minutes(path.duration_seconds)}분${isSolo && solo?.wait_seconds != null ? ` · 대기 ${minutes(solo.wait_seconds)}분` : ''}`}</Text> : null}
      {kind === 'RESERVATION' ? null : (
        <View style={styles.fare}>
          <Amount label={isSolo ? '예상 요금' : '1명일 때 예상 요금'} value={won(fare).replace(/원$/, '')} unit={fare == null ? '' : isSolo ? '원' : '원~'} />
          {isSolo ? null : <Text style={styles.sub}>{timeText(shared?.wait_seconds, shared?.duration_seconds)}</Text>}
          {!isSolo && shared?.max_saving_krw ? <Text style={styles.saving}>{`최대 ${won(shared.max_saving_krw)} 절약`}</Text> : null}
          {task.busy ? <ActivityIndicator color={color.primary} accessibilityLabel="예상 요금을 불러오는 중" /> : null}
        </View>
      )}
      {error ? (
        <View style={styles.fare}>
          <Failure>{error}</Failure>
          <Text style={styles.sub}>{`${missing} 없이도 계속 신청할 수 있어요.`}</Text>
          <Button kind="soft" title={`${missing} 다시 보기`} onPress={load} />
        </View>
      ) : null}
    </>
  );
}

const styles = StyleSheet.create({
  fare: { gap: 6 },
  sub: { fontSize: size.note, color: color.sub },
  saving: { fontSize: size.note, fontWeight: '700', color: color.primaryText },
});
