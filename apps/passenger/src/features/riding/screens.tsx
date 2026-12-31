import { Badge, Button, Heading, Icon, LinkRow, Note, Person, Rows, Stops, Text, color, size } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useMemo, type ReactNode } from 'react';
import { StyleSheet, View as Box } from 'react-native';

import { MainBar } from '../entry/main-bar';
import { RideMap } from './map';
import { DangerLink, MapPage, Page, VehicleCard, useBack } from './parts';
import { boardedCount, boardingTitle, seatOf, type Over, type Passenger, type Ride, type View } from './ride';
import { carNotice, pinsOf, ridingNote, routeTitle, stopLines, type RouteState } from './route';

const STATUS: Record<Passenger['status'], string> = { BOARDED: '탑승 완료', WAITING: '탑승 전', NO_SHOW: '미탑승', ALIGHTED: '하차' };
const OVER: Record<Over, { title: string; note: string }> = {
  ALIGHTED: { title: '택시에서 내렸어요', note: '하차가 확인됐어요. 남은 일행의 이동은 보여 드리지 않아요.' },
  NO_SHOW: { title: '타지 않은 것으로 처리됐어요', note: '기사님이 타지 않은 것으로 확인했어요.' },
  COMPLETED: { title: '이용을 마쳤어요', note: '운행이 끝났어요.' },
  INTERRUPTED: { title: '운행이 중단됐어요', note: '기사님이 운행을 중간에 끝냈어요.' },
  CANCELED: { title: '배차가 취소됐어요', note: '이 운행은 더 진행되지 않아요.' },
};

type Common = { failure: ReactNode; report: ReactNode; onBack: () => void };

export function BoardingScreen({ ride, failure, takeover, report, onBack }: Common & { ride: Ride; takeover: ReactNode }) {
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
      {ride.isBoarded && !ride.hasDeparted ? <Note title="타지 않았다면 기사님께 바로 알려 주세요." /> : null}
      {report}
    </Page>
  );
}

type RidingProps = Common & { ride: Ride; drive: RouteState; now: number; onBoarding: () => void; onShare: () => void; onEmergency: () => void };

const NO_ROUTE = { polyline: [], pins: [] };

export function RidingScreen({ ride, drive, now, failure, report, onBack, onBoarding, onShare, onEmergency }: RidingProps) {
  useBack(onBack);
  const { route, isFailed, fit } = drive;
  const { polyline, pins } = useMemo(() => (route ? { polyline: route.polyline, pins: pinsOf(route) } : NO_ROUTE), [route]);
  const notice = carNotice(route, now);
  const lines = stopLines(drive, ride.stops, now);
  return (
    <MapPage title={routeTitle(drive, ride.stops)} subtitle={ridingNote(drive, ride)} map={(height) => <RideMap line={polyline} pins={pins} car={route?.vehicle_location ?? null} fit={fit} height={height} />} onBack={onBack}>
      {failure}
      {isFailed ? <Note title="새 위치를 불러오지 못했어요. 잠시 후 다시 확인할게요" /> : null}
      {notice ? <Note title={notice} /> : null}
      {route && lines.length ? <Heading title={`다음 정차 · ${lines[0].title}`} /> : null}
      <Stops items={lines.map(({ key, mark, title, sub, time, isMine }) => ({ key: `${key}`, time: time || '-', title: `${mark}. ${title}`, sub: time ? sub.replace(`${time} `, '') : sub, isMine }))} />
      <LinkRow icon="share" title="안심 귀가 공유" sub="보호자에게 탑승 중인 택시 위치와 차량만 공유해요." onPress={onShare} />
      <LinkRow icon="car" title="탑승 확인 보기" sub={ride.vehicle.plate_number} onPress={onBoarding} />
      {report}
      <DangerLink title="긴급 도움 및 신고" onPress={onEmergency} />
    </MapPage>
  );
}

export function OverScreen({ view: { over, tripId, shareId }, report, onBack }: { view: Extract<View, { stage: 'OVER' }>; report: ReactNode; onBack: () => void }) {
  const router = useRouter();
  const { title, note } = OVER[over];
  return (
    <Page title={title} onBack={onBack} footer={<Button kind={shareId ? 'soft' : 'primary'} title="홈으로" onPress={onBack} />}>
      <Note title={note} />
      {report}
      {tripId && shareId ? <Button title="이용 상세 보기" onPress={() => router.push({ pathname: '/me/trips/[tripId]', params: { tripId } })} /> : null}
      {tripId && !shareId && over !== 'CANCELED' && over !== 'NO_SHOW' ? <Note title="정산이 끝나면 이용 내역에서 볼 수 있어요" /> : null}
    </Page>
  );
}

const styles = StyleSheet.create({
  boarded: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  boardedText: { fontSize: size.text, fontWeight: '700', color: color.primaryText },
});
