import { Badge, Button, Heading, Icon, Note, Person, Rows, Stops, Text, color, size } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useMemo, type ReactNode } from 'react';
import { ActivityIndicator, StyleSheet, View as Box } from 'react-native';

import { MainBar } from '../entry/main-bar';
import { RideMap } from './map';
import { DangerLink, Page, RideMapPage, VehicleCard, useBack } from './parts';
import { boardedCount, boardingTitle, isWaitingFare, seatOf, type Over, type Passenger, type Ride, type View } from './ride';
import { carNotice, pinsOf, ridingNote, routeTitle, stopLines, type RouteState } from './route';

const STATUS: Record<Passenger['status'], string> = { BOARDED: '탑승 완료', WAITING: '탑승 전', NO_SHOW: '미탑승', ALIGHTED: '하차' };
const OVER: Record<Over, { title: string; note: string }> = {
  ALIGHTED: { title: '택시에서 내렸어요', note: '함께 탄 사람이 모두 내리면 요금이 정해져요.' },
  NO_SHOW: { title: '타지 않은 것으로 처리됐어요', note: '기사님이 타지 않은 것으로 확인했어요.' },
  COMPLETED: { title: '택시에서 내렸어요', note: '운행이 끝나 요금을 계산하고 있어요.' },
  INTERRUPTED: { title: '운행이 중단됐어요', note: '기사님이 운행을 중간에 끝냈어요.' },
  CANCELED: { title: '배차가 취소됐어요', note: '이 운행은 더 진행되지 않아요.' },
};

type Common = { failure: ReactNode; report: ReactNode; onBack: () => void };

export function BoardingScreen({ ride, failure, takeover, stops, report, onBack }: Common & { ride: Ride; takeover: ReactNode; stops?: ReactNode }) {
  const title = boardingTitle(ride);
  return (
    <Page title={title} subtitle={ride.isBoarded ? '도착과 탑승을 개인별로 확인했어요.' : '차량 번호를 확인하고 타세요.'} onBack={onBack} bar={<MainBar active="택시 호출" />}>
      {failure}
      {takeover}
      <VehicleCard vehicle={ride.vehicle} />
      {ride.isBoarded ? null : (
        <Rows
          items={[
            ['승차 지점', `${ride.pickup.name} ${ride.pickup.bay_name}`, 'pin'],
            ...(ride.pickup.entrance_name ? [['출입구', ride.pickup.entrance_name, 'walk'] as [string, string, 'walk']] : []),
            ['일행 PIN', ride.pin, 'shield'],
          ]}
        />
      )}
      {ride.passengers.map((p) => (
        <Person
          key={p.participant_id} isMe={p.participant_id === ride.me.participant_id} mark={p.display_name.slice(0, 1)} title={`${p.display_name}${p.participant_id === ride.me.participant_id ? ' · 나' : ''}`}
          sub={[seatOf(p.seat), p.arrived_at ? '도착 완료' : ''].filter(Boolean).join(' · ')} right={
            p.status === 'BOARDED' ? <Box style={styles.boarded}><Icon name="checked" size={18} /><Text style={styles.boardedText}>{STATUS.BOARDED}</Text></Box> : <Badge text={STATUS[p.status]} tone="plain" />
          }
        />
      ))}
      <Rows items={[['탑승 확인', `${ride.passengers.length}명 중 ${boardedCount(ride)}명`, 'people'], ['일행 PIN', ride.isPinChecked ? '확인 완료' : '확인 전', 'shield']]} />
      {stops}
      {ride.isBoarded && !ride.hasDeparted ? <Note title="타지 않았다면 기사님께 바로 알려 주세요." /> : null}
      {report}
    </Page>
  );
}

type RidingProps = Common & { ride: Ride; drive: RouteState; now: number; onBoarding: () => void; onShare: () => void; onEmergency: () => void };

const NO_ROUTE = { polyline: [], pins: [] };

export function StopList({ ride, drive, now }: Pick<RidingProps, 'ride' | 'drive' | 'now'>) {
  const lines = stopLines(drive, ride.stops, now);
  return lines.length ? (
    <>
      <Heading title="내리는 순서" />
      <Stops items={lines.map(({ key, mark, title, sub, time, isMine }) => ({ key: `${key}`, time: time || '-', title: `${mark}. ${title}`, sub: time ? sub.replace(`${time} `, '') : sub, isMine }))} />
    </>
  ) : null;
}

export function RidingScreen({ ride, drive, now, failure, report, onBack, onBoarding, onShare, onEmergency }: RidingProps) {
  useBack(onBack);
  const { route, isFailed, fit, trail } = drive;
  const { polyline, pins } = useMemo(() => (route ? { polyline: route.polyline, pins: pinsOf(route) } : NO_ROUTE), [route]);
  const notice = isFailed ? '새 위치를 불러오지 못했어요. 잠시 후 다시 확인할게요' : carNotice(route, now);
  return (
    <RideMapPage
      title={routeTitle(drive, ride.stops)} subtitle={ridingNote(drive, ride)} onBack={onBack}
      map={(height) => <RideMap line={polyline} trail={trail} pins={pins} car={route?.vehicle_location ?? null} fit={fit} height={height} />}>
      {failure}
      {notice ? <Note title={notice} /> : null}
      <Box style={styles.legend}>
        <Legend tint={color.faint} text="지나온 길" />
        <Legend tint={color.primary} text="내 하차지까지 남은 길" />
      </Box>
      <Box style={styles.actions}>
        <Box style={styles.action}><Button small kind="soft" title="운행 정보" onPress={onBoarding} /></Box>
        <Box style={styles.action}><Button small kind="soft" title="안심 귀가 공유" onPress={onShare} /></Box>
      </Box>
      {report}
      <DangerLink title="긴급 도움 및 신고" onPress={onEmergency} />
    </RideMapPage>
  );
}

function Legend({ tint, text }: { tint: string; text: string }) {
  return <Box style={styles.boarded}><Box style={[styles.road, { backgroundColor: tint }]} /><Text style={styles.legendText}>{text}</Text></Box>;
}

export function OverScreen({ view: { over, tripId, shareId, fare }, report, onBack }: { view: Extract<View, { stage: 'OVER' }>; report: ReactNode; onBack: () => void }) {
  const router = useRouter();
  const { title, note } = OVER[over];
  if (isWaitingFare({ over }))
    return (
      <Page title={title} onBack={onBack}>
        {fare === 'HELD' ? (
          <Note title="요금을 확인하고 있어요">아직 내지 않아도 돼요. 확인이 끝나면 결제 화면으로 넘어가요.</Note>
        ) : (
          <>
            <ActivityIndicator size="large" color={color.primary} accessibilityLabel="요금을 기다리는 중" />
            <Note title="잠시만 기다려 주세요">{`요금이 정해지면 결제 화면으로 넘어가요.\n${note}`}</Note>
          </>
        )}
        {report}
      </Page>
    );
  return (
    <Page title={title} onBack={onBack} footer={<Button kind={shareId ? 'soft' : 'primary'} title="홈으로" onPress={onBack} />}>
      <Note title={note} />
      {report}
      {tripId && shareId ? <Button title="이용 상세 보기" onPress={() => router.push({ pathname: '/me/trips/[tripId]', params: { tripId } })} /> : null}
      {tripId && !shareId && over === 'INTERRUPTED' ? <Note title="정산이 끝나면 이용 내역에서 볼 수 있어요" /> : null}
    </Page>
  );
}

const styles = StyleSheet.create({
  legend: { flexDirection: 'row', flexWrap: 'wrap', gap: 16 },
  legendText: { fontSize: size.note, color: color.sub },
  road: { width: 18, height: 5, borderRadius: 3 },
  actions: { flexDirection: 'row', gap: 8 },
  action: { flex: 1 },
  boarded: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  boardedText: { fontSize: size.text, fontWeight: '700', color: color.primaryText },
});
