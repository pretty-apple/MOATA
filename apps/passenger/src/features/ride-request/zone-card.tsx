import { color, Theme } from '@moata/shared';
import { useContext } from 'react';
import { Pressable, StyleSheet, Text, View } from 'react-native';

import { minutes } from './format';
import { zoneSeconds, type CongestionLevel, type Zone, type ZoneEstimate, type ZoneTime } from './zones';

const LEVEL: Record<CongestionLevel, [string, string, string]> = {
  LOW: ['여유', '#007d5a', '#e3f6ef'],
  MEDIUM: ['보통', '#9a5b00', '#fdf1de'],
  HIGH: ['혼잡', '#c9384b', '#fdeaec'],
};

type Props = { zone: Zone; estimates: ZoneEstimate[]; time: ZoneTime; isChosen: boolean; isRecommended: boolean; onChoose: () => void };

export function ZoneCard({ zone, estimates, time, isChosen, isRecommended, onChoose }: Props) {
  const theme = useContext(Theme);
  const { walk, wait } = zoneSeconds(zone, estimates, time);
  const [level, ink, paper] = zone.congestion_level && time === 'now' ? LEVEL[zone.congestion_level] : [];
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
      style={[styles.card, isChosen ? { borderColor: theme.primary, backgroundColor: theme.tint } : null, zone.is_closed ? styles.closed : null]}>
      <View style={styles.top}>
        <Text style={styles.name}>{zone.name}</Text>
        {zone.is_closed ? <Text style={styles.badge}>통제 중</Text> : level ? <Text style={[styles.badge, { color: ink, backgroundColor: paper }]}>{level}</Text> : null}
        <Text style={[styles.total, isChosen ? { color: theme.primary } : null]}>{total === null || zone.is_closed ? '' : `총 ${total}분`}</Text>
      </View>
      {zone.is_closed ? null : (
        <Text style={styles.time}>
          {walk === null ? '도보 확인 중' : `도보 ${minutes(walk)}분`} + {wait === null ? '대기 확인 중' : `대기 ${minutes(wait)}분`}
        </Text>
      )}
      {zone.is_closed || !details ? null : <Text style={styles.details}>{details}</Text>}
    </Pressable>
  );
}

const styles = StyleSheet.create({
  card: { padding: 16, gap: 6, borderWidth: 1, borderColor: color.line, borderRadius: 12 },
  closed: { opacity: 0.55 },
  top: { flexDirection: 'row', alignItems: 'center', gap: 10 },
  name: { flexShrink: 1, fontSize: 16, fontWeight: '700', color: color.ink },
  badge: { paddingHorizontal: 10, paddingVertical: 3, borderRadius: 8, overflow: 'hidden', fontSize: 12, fontWeight: '700', color: color.sub, backgroundColor: '#eef1f6' },
  total: { marginLeft: 'auto', fontSize: 16, fontWeight: '800', color: color.ink },
  time: { fontSize: 14, fontWeight: '600', color: color.ink },
  details: { fontSize: 13, color: color.sub },
});
