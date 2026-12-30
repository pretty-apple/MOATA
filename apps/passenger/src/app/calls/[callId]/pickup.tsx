import { CallActions, rematchOf } from '../../../features/pickup/call-actions';
import { ArrivalPanel } from '../../../features/pickup/arrival';
import { Alternatives } from '../../../features/pickup/alternatives';
import { Button, Failure, Note, Rows, Screen, color, fileUrl, koreaTime, useLive, useStream } from '@moata/shared';
import * as Location from 'expo-location';
import { Redirect, useLocalSearchParams, useRouter } from 'expo-router';
import { useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from 'react';
import { ActivityIndicator, Image, StyleSheet, Text, View } from 'react-native';

import { api, useSession } from '../../../features/auth/api';
import { BenefitsLink } from '../../../features/benefits/BenefitsLink';
import { AiCall } from '../../../features/pickup/ai-call';
import { arrivalInbox } from '../../../features/pickup/arrival-received';
import { createAssignment, watchOf, type Assigned } from '../../../features/pickup/assignment';
import { CarPanel } from '../../../features/pickup/car-panel';
import { DriverMessages } from '../../../features/pickup/driver-messages';
import { createChanges, isPending, watchOf as watchChanges } from '../../../features/pickup/changes';
import { createGuide, isMoveBlocked } from '../../../features/pickup/guide';
import { ShareLocation } from '../../../features/pickup/share-location';
import { walkMap } from '../../../features/pickup/walk';
import { RideMap } from '../../../features/riding/map';

type Row = [string, string];
const TAXI = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };
const GUIDE_WATCH = { every: 10_000, deadline: null };

/** 권한은 AiCall이 묻고 위치도 계속 받는다. 여기서는 이미 받은 위치만 쓴다. */
async function locate() {
  if (!(await Location.getForegroundPermissionsAsync()).granted) return null;
  const found = await Location.getLastKnownPositionAsync({ maxAge: 30_000, requiredAccuracy: 100 });
  return found && { lat: found.coords.latitude, lng: found.coords.longitude };
}

export default function Pickup() {
  const { callId } = useLocalSearchParams<{ callId: string }>();
  const { session } = useSession();
  return <Assignment key={`${session}/${callId}`} callId={callId} session={session} />;
}

function Frame({ title, subtitle, children }: { title: string; subtitle?: string; children: ReactNode }) {
  const router = useRouter();
  return (
    <Screen title={title} subtitle={subtitle} onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}>
      {children}
    </Screen>
  );
}

/** 확정된 배정이 있을 때만 승차 안내를 연다. 배정이 없으면 호출 화면으로 돌려보낸다. */
function Assignment({ callId, session }: { callId: string; session: number }) {
  const router = useRouter();
  const rematches = useMemo(() => rematchOf(session), [session]);
  const store = useMemo(
    () => createAssignment({ request: api.inSession(session), callId, leftOf: () => rematches.heldOf(callId)?.command ?? null }),
    [callId, session, rematches],
  );
  const state = useSyncExternalStore(store.subscribe, store.get, store.get);
  const { stage, trip, error } = state;
  useLive(store, api.clock, watchOf(state));
  useStream('customer', api, store.onEvent);
  // 재탐색을 접수했거나 결과를 모르게 되면 이전 운행을 바로 숨기고, 저장되지 않은 것을 알면 다시 확인한다
  useEffect(() => rematches.subscribe(() => void store.load()), [rematches, store]);
  const readHeld = () => rematches.heldOf(callId);
  const held = useSyncExternalStore(rematches.subscribe, readHeld, readHeld)?.command;
  // 잠시 확인 중(CHECKING)인 동안에는 받은 도착 연락을 남긴다.
  useEffect(() => {
    if (stage === 'NONE' || stage === 'DENIED' || stage === 'RIDING') arrivalInbox.end(session, callId);
    else if (trip) arrivalInbox.keepTrip(session, callId, trip.trip_id);
  }, [stage, trip, session, callId]);

  const failure = error ? (
    <>
      <Failure>{error}</Failure>
      <Button kind="soft" title="배차 다시 확인" onPress={() => void store.load()} />
    </>
  ) : null;
  if (stage === 'NONE') return <Redirect href={{ pathname: '/calls/[callId]', params: { callId } }} />;
  if (stage === 'RIDING') return <Redirect href={{ pathname: '/calls/[callId]/ride', params: { callId } }} />;
  if (stage === 'DENIED')
    return (
      <Frame title="승차 안내">
        <Note title="배정 정보를 볼 수 없어요">이 호출의 일행인지 확인하지 못했어요. 잠시 뒤 다시 확인해 주세요.</Note>
        {failure ?? <ActivityIndicator accessibilityLabel="배차를 확인하는 중" />}
        <Button kind="soft" title="홈으로" onPress={() => router.dismissTo('/')} />
      </Frame>
    );
  // 이전 차량·연락은 숨기되 미결 안내, 같은 키 재시도와 다시 확인은 남긴다
  if (!trip && held)
    return (
      <Frame title="승차 안내">
        {error ? <Failure>{error}</Failure> : null}
        <CallActions callId={callId} tripId={held.tripId} version={held.version} latestVersion={store.latestVersion} onChange={store.load} />
      </Frame>
    );
  if (!trip)
    return (
      <Frame title="승차 안내">
        {stage === 'CHECKING' ? <Note title="배차를 확인하고 있어요">확인이 끝나면 차량과 승차 지점을 보여 드릴게요.</Note> : null}
        {failure ?? <ActivityIndicator accessibilityLabel="배차를 확인하는 중" />}
      </Frame>
    );
  const key = [trip.trip_id, trip.proposal_id, trip.pickup?.pickup_zone_id, trip.pickup?.bay_id, trip.vehicle.plate_number].join('/');
  return <PickupGuide key={key} trip={trip} session={session} recheck={store.load} failure={failure} />;
}

function PickupGuide({ trip, session, recheck, failure }: { trip: Assigned; session: number; recheck: () => Promise<void>; failure: ReactNode }) {
  const { call_id: callId, vehicle } = trip;
  const ride = JSON.stringify([session, callId, trip.trip_id, vehicle.plate_number]);
  const store = useMemo(() => createGuide({ request: api.inSession(session), assignment: trip, onDoubt: () => void recheck(), locate }), []); // 배정이 바뀌면 key가 달라져 새로 만든다
  const { guide, isHeld, error } = useSyncExternalStore(store.subscribe, store.get, store.get);
  const changes = useMemo(() => createChanges({ request: api.inSession(session), callId }), [session, callId]);
  const change = useSyncExternalStore(changes.subscribe, changes.get, changes.get);
  const walk = useMemo(() => guide && walkMap(guide), [guide]);
  // 위치를 놓쳐 길이 잠깐 사라져도 승객이 옮긴 지도를 되돌리지 않게, 한 번 맞춘 뒤에는 그대로 둔다
  const [hasLine, setHasLine] = useState(false);
  if (!hasLine && walk?.line.length) setHasLine(true);
  const isBlocked = isMoveBlocked(trip, guide) || isPending(change.data) || !!change.data?.current?.is_closed;
  useLive(store, api.clock, GUIDE_WATCH);
  useLive(changes, api.clock, watchChanges(change.data, isBlocked));
  useStream('customer', api, changes.onEvent);

  return (
    <Frame title="승차 안내" subtitle={isHeld ? undefined : isBlocked ? '지금은 이동하지 마세요.' : '차량 번호를 확인하고 타세요.'}>
      {failure}
      {isBlocked && !isHeld && !isPending(change.data) ? <Note title="승차 지점이 막혔어요">배차는 그대로예요. 지금은 승차 지점으로 이동하지 말고 기다려 주세요. 풀리면 다시 안내할게요.</Note> : null}
      {!isHeld && !failure ? <Alternatives {...change} isBlocked={isBlocked} session={session} reload={changes.load} /> : null}
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={() => void store.load()} />
        </>
      ) : null}
      {isHeld || isBlocked ? null : (
        <Rows items={[...(trip.leave_at ? [['출발 권장', koreaTime(trip.leave_at)] as Row] : []), ['승차 시각', koreaTime(trip.pickup_at)], ...(trip.boarding_deadline_at ? [['승차 마감', koreaTime(trip.boarding_deadline_at)] as Row] : [])]} />
      )}
      {trip.party_pin && !isHeld && !isBlocked ? <Note title={`일행 PIN ${trip.party_pin}`}>기사님이 물어보면 이 번호를 알려 주세요.</Note> : null}
      {guide ? (
        <>
          {walk && !isBlocked ? <RideMap {...walk} car={null} fit={hasLine ? 1 : 0} /> : null}
          {isBlocked ? null : (
            <Rows
              items={[
                ['승차 지점', `${guide.pickup.name} ${guide.pickup.bay_name}`],
                ...(guide.sign_text ? [['표지판', guide.sign_text] as Row] : []),
                ...(guide.walk_seconds === null ? [] : [['걷는 시간', `약 ${Math.ceil(guide.walk_seconds / 60)}분`] as Row]),
              ]}
            />
          )}
          <View style={styles.driver}>
            {guide.driver?.photo_url ? <Image source={{ uri: fileUrl(guide.driver.photo_url) }} accessibilityLabel={`${guide.driver.name} 기사님 사진`} style={styles.photo} /> : null}
            <View style={styles.driverText}>
              <Text style={styles.name}>{guide.driver?.name ?? trip.driver_name} 기사님</Text>
              {trip.driver_rating ? <Text style={styles.sub}>평점 {trip.driver_rating.toFixed(1)}</Text> : null}
              {guide.driver ? <Text style={styles.sub}>{guide.driver.photo_url ? '타기 전에 얼굴을 확인해 주세요.' : '등록된 사진이 없어요.'}</Text> : null}
            </View>
          </View>
          <Rows
            items={[
              ['차량 번호', guide.vehicle.plate_number],
              ['차량', [guide.vehicle.color, guide.vehicle.model, TAXI[guide.vehicle.taxi_type]].filter(Boolean).join(' · ')],
            ]}
          />
          <CarPanel trip={failure ? { ...trip, driver_eta_seconds: null } : trip} isBlocked={isBlocked} onRefresh={async () => void (await Promise.all([recheck(), store.load()]))} />
          <AiCall key={ride} callId={encodeURIComponent(callId)} ride={ride} />
          <ShareLocation callId={encodeURIComponent(callId)} />
          <BenefitsLink callId={callId} />
        </>
      ) : isHeld ? null : error ? (
        <Rows
          items={[
            ...(trip.pickup && !isBlocked ? [['승차 지점', `${trip.pickup.name} ${trip.pickup.bay_name}`] as Row] : []),
            ['차량 번호', vehicle.plate_number],
            ['차량', [vehicle.color, vehicle.model].filter(Boolean).join(' · ') || '확인 중'],
            ['기사님', trip.driver_name],
          ]}
        />
      ) : (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      )}
      {!isHeld && !failure && <>
        {!isBlocked && guide ? <ArrivalPanel session={session} callId={callId} proposalId={trip.proposal_id} recheck={recheck} /> : null}
        <DriverMessages key={ride} callId={callId} session={session} tripId={trip.trip_id} />
        <CallActions callId={callId} tripId={trip.trip_id} version={trip.state_version} onChange={recheck} />
      </>}
      {trip.stops.length && !isHeld ? <Rows items={trip.stops.map((stop): Row => [`하차 · ${stop.name}`, stop.eta ? `${koreaTime(stop.eta)} 예정` : '시각 확인 중'])} /> : null}
    </Frame>
  );
}

const styles = StyleSheet.create({
  driver: { flexDirection: 'row', alignItems: 'center', gap: 14 },
  photo: { width: 72, height: 72, borderRadius: 36, backgroundColor: color.line },
  driverText: { flex: 1, minWidth: 0 },
  name: { fontSize: 17, fontWeight: '700', color: color.ink },
  sub: { marginTop: 4, fontSize: 13, color: color.sub },
});
