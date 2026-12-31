import { ApiError, Button, color, Failure, Heading, Icon, size, useTask, Text, type IconName } from '@moata/shared';
import { useEffect, useRef, useState } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, View } from 'react-native';

import { getPoolEstimate, getRouteEstimate, type PoolEstimate, type RouteEstimate } from './api';
import { distance, minutes, won } from './format';
import type { RideRoute } from './handoff';

const timeText = (waitSeconds?: number | null, rideSeconds?: number | null) =>
  [waitSeconds == null ? '' : `대기 ${minutes(waitSeconds)}분`, rideSeconds == null ? '' : `이동 ${minutes(rideSeconds)}분`].filter(Boolean).join(' · ') || '시간 확인 중';

type Props = { route: RideRoute; isSolo: boolean; onChoose: (isSolo: boolean) => void; onRefuse: (reason: string) => void; onPath: (polyline: string) => void };

/** 예상을 견주어 호출 방식을 고른다. 예상을 못 받아도 고르고 계속할 수 있고, 갈 수 없는 경로(422)일 때만 onRefuse로 알린다. */
export function RideEstimates({ route, isSolo, onChoose, onRefuse, onPath }: Props) {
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
  const failure = [pathTask.error && `경로: ${pathTask.error}`, poolTask.error && `같이 타기 예상: ${poolTask.error}`].filter(Boolean).join('\n');
  return (
    <>
      {path ? <Text style={styles.path}>{distance(path.distance_meters)} · 약 {minutes(path.duration_seconds)}분</Text> : null}
      <Heading title="호출 방식" right={<Text style={styles.time}>1명일 때 예상 요금</Text>} />
      <View role="radiogroup" aria-label="호출 방식" style={styles.options}>
        <Option
          icon="people" name="같이 타기" isOn={!isSolo} onPress={() => onChoose(false)} time={timeText(shared?.wait_seconds, shared?.duration_seconds)}
          fare={`${won(shared?.min_fare_estimate_krw)}${shared?.min_fare_estimate_krw == null ? '' : '~'}`} saving={shared?.max_saving_krw ? `최대 ${won(shared.max_saving_krw)} 절약` : ''}
        />
        <Option
          icon="car" name="일반 호출" isOn={isSolo} onPress={() => onChoose(true)} time={timeText(solo?.wait_seconds, path?.duration_seconds)}
          fare={won(solo?.fare_estimate_krw ?? pool?.solo_fare_estimate_krw)}
        />
      </View>
      {pathTask.busy || poolTask.busy ? <ActivityIndicator color={color.primary} accessibilityLabel="예상 요금을 불러오는 중" /> : null}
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

type OptionProps = { icon: IconName; name: string; time: string; fare: string; saving?: string; isOn: boolean; onPress: () => void };

function Option({ icon, name, time, fare, saving, isOn, onPress }: OptionProps) {
  return (
    <Pressable onPress={onPress} role="radio" aria-checked={isOn} style={[styles.option, isOn ? styles.chosen : null]}>
      <View style={styles.top}>
        <View style={[styles.mark, isOn ? { backgroundColor: color.primary } : null]}><Icon name={icon} size={18} tint={isOn ? color.white : color.primary} /></View>
        <View style={styles.text}>
          <Text style={styles.name}>{name}</Text>
          <Text style={styles.time}>{time}</Text>
        </View>
        <Text style={[styles.fare, isOn ? { color: color.primaryText } : null]}>{fare}</Text>
      </View>
      {saving ? <Text style={styles.saving}>{saving}</Text> : null}
    </Pressable>
  );
}

const styles = StyleSheet.create({
  options: { gap: 10 },
  path: { fontSize: size.text, color: color.sub },
  option: { overflow: 'hidden', borderWidth: 1, borderColor: color.border, borderRadius: 12, backgroundColor: color.white },
  chosen: { borderColor: color.primary, backgroundColor: color.field },
  top: { minHeight: 64, paddingHorizontal: 12, paddingVertical: 10, flexDirection: 'row', alignItems: 'center', gap: 12 },
  mark: { width: 32, height: 32, borderRadius: 16, alignItems: 'center', justifyContent: 'center', backgroundColor: color.tint },
  text: { flex: 1, minWidth: 0, gap: 3 },
  name: { fontSize: size.body, fontWeight: '700', color: color.ink },
  fare: { flexShrink: 1, fontSize: size.lead, fontWeight: '800', textAlign: 'right', color: color.ink },
  time: { fontSize: size.note, color: color.sub },
  saving: { paddingLeft: 56, paddingRight: 12, paddingVertical: 8, fontSize: size.note, fontWeight: '700', color: color.primaryText, backgroundColor: color.tint },
});
