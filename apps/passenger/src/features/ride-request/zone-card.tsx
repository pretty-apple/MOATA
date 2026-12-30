import { color, size, Text } from '@moata/shared';
import { Pressable, StyleSheet, View } from 'react-native';

import { minutes } from './format';
import { zoneSeconds, type CongestionLevel, type Zone, type ZoneEstimate, type ZoneTime } from './zones';

const LEVEL: Record<CongestionLevel, [string, string]> = {
  LOW: ['여유', color.primaryText],
  MEDIUM: ['보통', color.sub],
  HIGH: ['혼잡', color.bad],
};

type Props = { zone: Zone; estimates: ZoneEstimate[]; time: ZoneTime; isChosen: boolean; isRecommended: boolean; onChoose: () => void };

export function ZoneCard({ zone, estimates, time, isChosen, isRecommended, onChoose }: Props) {
  const { walk, wait } = zoneSeconds(zone, estimates, time);
  const [level, ink] = zone.congestion_level && time === 'now' ? LEVEL[zone.congestion_level] : [];
  // 합계는 화면에 보이는 두 분을 더한다. 초를 더해 올리면 "도보 2분 + 대기 2분"이 3분으로 보일 수 있다
  const total = walk === null || wait === null ? null : minutes(walk) + minutes(wait);
  const counts: [string, number | null | undefined, string][] =
    time === 'now'
      ? [['대기', zone.waiting_passenger_count, '명'], ['진입', zone.entering_vehicle_count, '대'], ['빈 칸', zone.free_bay_count, '개']]
      : [['더 탈 수 있는 인원', (time === 'in5' ? zone.forecast_5m : zone.forecast_10m)?.remaining_capacity, '명']];
  const details = [...counts.filter(([, count]) => count != null).map(([name, count, unit]) => `${name} ${count}${unit}`), ...(isRecommended ? ['추천'] : [])].join(' · ');
  return (
    <Pressable
      onPress={onChoose} disabled={zone.is_closed} role="radio" aria-checked={isChosen} aria-disabled={zone.is_closed}
      style={[styles.zone, isChosen ? styles.chosen : null, zone.is_closed ? styles.closed : null]}>
      <View style={styles.text}>
        <View style={styles.top}>
          <Text style={styles.name}>{zone.name}</Text>
          {zone.is_closed ? <Text style={styles.level}>통제 중</Text> : level ? <Text style={[styles.level, { color: ink }]}>{level}</Text> : null}
        </View>
        {zone.is_closed ? null : (
          <Text style={styles.time}>
            {walk === null ? '도보 확인 중' : `도보 ${minutes(walk)}분`} + {wait === null ? '대기 확인 중' : `대기 ${minutes(wait)}분`}
          </Text>
        )}
        {zone.is_closed || !details ? null : <Text style={styles.details}>{details}</Text>}
      </View>
      {total === null || zone.is_closed ? null : <Text style={[styles.total, isChosen ? styles.totalOn : null]}>{`총 ${total}분`}</Text>}
    </Pressable>
  );
}

const styles = StyleSheet.create({
  zone: { minHeight: 68, paddingHorizontal: 8, paddingVertical: 10, flexDirection: 'row', alignItems: 'center', gap: 12, borderRadius: 12 },
  chosen: { backgroundColor: color.tintStrong },
  closed: { opacity: 0.55 },
  text: { flex: 1, minWidth: 0, gap: 3 },
  top: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', columnGap: 8 },
  name: { flexShrink: 1, fontSize: size.body, fontWeight: '700', color: color.ink },
  level: { fontSize: size.note, fontWeight: '700', color: color.sub },
  total: { fontSize: size.item, fontWeight: '700', color: color.ink },
  totalOn: { fontSize: size.title, fontWeight: '800', color: color.primaryText },
  time: { fontSize: size.text, fontWeight: '600', color: color.ink },
  details: { fontSize: size.note, color: color.sub },
});
