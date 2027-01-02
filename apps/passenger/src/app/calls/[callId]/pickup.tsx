import { CallActions, rematchOf } from '../../../features/pickup/call-actions';
import { ArrivalPanel } from '../../../features/pickup/arrival';
import { Alternatives } from '../../../features/pickup/alternatives';
import { Button, Failure, Note, Person, Plate, Rows, Screen, Text, color, fileUrl, koreaTime, size, useLive, useStream, type IconName } from '@moata/shared';
import * as Location from 'expo-location';
import { Redirect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { api, useSession } from '../../../features/auth/api';
import { BenefitsLink } from '../../../features/benefits/BenefitsLink';
import { AiCall } from '../../../features/pickup/ai-call';
import { arrivalInbox } from '../../../features/pickup/arrival-received';
import { createAssignment, watchOf, type Assigned } from '../../../features/pickup/assignment';
import { CarPanel } from '../../../features/pickup/car-panel';
import { isLate, nextCar, type Car } from '../../../features/pickup/car-location';
import { DriverMessages } from '../../../features/pickup/driver-messages';
import { createChanges, isPending, watchOf as watchChanges } from '../../../features/pickup/changes';
import { crossingOf, findNext, isSure, metersBetween, NO_CROSSING, nextCrossing, noteOf, pollMs, type Guidance } from '../../../features/pickup/find';
import { FindCard } from '../../../features/pickup/find-card';
import { createGuide, isMoveBlocked } from '../../../features/pickup/guide';
import { placeOf } from '../../../features/pickup/place';
import { ShareLocation } from '../../../features/pickup/share-location';
import { nextButton } from '../../../features/pickup/street';
import { useStill } from '../../../features/pickup/use-still';
import { useTracker } from '../../../features/pickup/use-tracker';
import { walkMap } from '../../../features/pickup/walk';
import { distance } from '../../../features/ride-request/format';
import { RideMap } from '../../../features/riding/map';
import { MapPage } from '../../../features/riding/parts';

type Row = [string, string, IconName];
const TAXI = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };
const AI_CALL = require('../../../../assets/home/find.png');
const SIDE = 20;
const CARD_TOP = 54;
const CARD_HEIGHT = 64;
const QUICK_ROOM = 108;
const PHOTO_BUTTON = '차가 안 보여요 · 주변 사진 보기';
const PHOTO_HINT = '누르면 AI가 내 위치와 함께 기사님께 바로 물어봐요.';

/** 첫 위치를 받기 전에 휴대폰이 마지막으로 알던 위치. 권한은 useTracker가 묻는다. */
async function locateLast() {
  if (!(await Location.getForegroundPermissionsAsync()).granted) return null;
  const found = await Location.getLastKnownPositionAsync({ maxAge: 30_000, requiredAccuracy: 100 });
  return found && { lat: found.coords.latitude, lng: found.coords.longitude };
}

export default function Pickup() {
  const { callId } = useLocalSearchParams<{ callId: string }>();
  const { session } = useSession();
  return <Assignment key={`${session}/${callId}`} callId={callId} session={session} />;
}

function useGoBack() {
  const router = useRouter();
  return useCallback(() => (router.canGoBack() ? router.back() : router.replace('/')), [router]);
}

function Frame({ title, subtitle, children }: { title: string; subtitle?: string; children: ReactNode }) {
  return (
    <Screen title={title} subtitle={subtitle} onBack={useGoBack()}>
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
        {failure ?? <ActivityIndicator color={color.primary} accessibilityLabel="배차를 확인하는 중" />}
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
        {failure ?? <ActivityIndicator color={color.primary} accessibilityLabel="배차를 확인하는 중" />}
      </Frame>
    );
  const key = [trip.trip_id, trip.proposal_id, trip.pickup?.pickup_zone_id, trip.pickup?.bay_id, trip.vehicle.plate_number].join('/');
  return <PickupGuide key={key} trip={trip} session={session} recheck={store.load} failure={failure} />;
}

function PickupGuide({ trip, session, recheck, failure }: { trip: Assigned; session: number; recheck: () => Promise<void>; failure: ReactNode }) {
  const { call_id: callId, vehicle } = trip;
  const { found, heading, isDenied, latest } = useTracker();
  const isStill = useStill();
  const ride = JSON.stringify([session, callId, trip.trip_id, vehicle.plate_number]);
  const store = useMemo(() => createGuide({ request: api.inSession(session), assignment: trip, onDoubt: () => void recheck(), locate: async () => placeOf(latest(), Date.now()) ?? (await locateLast()) }), []); // 배정이 바뀌면 key가 달라져 새로 만든다
  const { guide, isHeld, error } = useSyncExternalStore(store.subscribe, store.get, store.get);
  const changes = useMemo(() => createChanges({ request: api.inSession(session), callId }), [session, callId]);
  const change = useSyncExternalStore(changes.subscribe, changes.get, changes.get);
  const walk = useMemo(() => guide && walkMap(guide), [guide]);
  // 위치를 놓쳐 길이 잠깐 사라져도 승객이 옮긴 지도를 되돌리지 않게, 한 번 맞춘 뒤에는 그대로 둔다
  const [hasLine, setHasLine] = useState(false);
  if (!hasLine && walk?.line.length) setHasLine(true);
  const isBlocked = isMoveBlocked(trip, guide) || isPending(change.data) || !!change.data?.current?.is_closed;
  const [car, setCar] = useState<Car | null>(null);
  useStream('customer', api, (event) => setCar((shown) => nextCar(shown, event, trip.trip_id)));
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => tick((n) => n + 1), 1000);
    return () => clearInterval(timer);
  }, []);
  const me = useMemo(() => found && { lat: found.coords.latitude, lng: found.coords.longitude, accuracy: found.coords.accuracy, at: found.timestamp }, [found]);
  const [count, setCount] = useState(NO_CROSSING);
  const counted = nextCrossing(count, guide, me?.accuracy ?? null);
  if (counted !== count) setCount(counted);
  const pickup = walk?.pins[0] ?? null;
  const isCarLate = !car || isLate(car, api.clock.now());
  const isArrived = !!trip.boarding_deadline_at;
  const isHidden = isBlocked || isHeld || !!failure;
  const sureMe = isSure(me, Date.now()) ? me : null;
  const freshCar = isCarLate ? null : car;
  const [photoRide, setPhotoRide] = useState<string | null>(null);
  const nextRide = nextButton(photoRide, { ride, isArrived, me: sureMe, car: freshCar });
  if (nextRide !== photoRide) setPhotoRide(nextRide);
  const [isPhotoOpen, setPhotoOpen] = useState(false);
  const [wantsBig, setWantsBig] = useState(false);
  if (isHidden && wantsBig) setWantsBig(false);
  const isBig = wantsBig && !isHidden;
  const [area, setArea] = useState(0);
  const photoY = useRef(0);
  const findCar = useRef(() => {});
  const sheet = useRef({ open: () => {}, stay: () => {} });
  const setBig = useCallback((next: boolean) => {
    setWantsBig(next);
    if (!next) sheet.current.open();
  }, []);
  const keepPhoto = (y: number) => {
    photoY.current = y;
    sheet.current.stay();
  };
  const last = useRef<Guidance | null>(null);
  const guidance = walk && pickup
    ? findNext({ isHidden, fix: me, heading, pickup, line: walk.line, crossing: counted.place, isArrived, car, isCarLate, now: Date.now() }, last.current)
    : null;
  last.current = guidance;
  const carSeconds = isCarLate || isArrived ? null : trip.driver_eta_seconds ?? null;
  const note = guidance && noteOf(guidance, carSeconds);
  const { top } = useSafeAreaInsets();
  const [cardHeight, setCardHeight] = useState(CARD_HEIGHT);
  useLive(store, api.clock, { every: pollMs(me, pickup, guide && crossingOf(guide)), deadline: null });
  const hasFix = !!me;
  useEffect(() => {
    if (hasFix) void store.settled().then(store.refresh);
  }, [hasFix, store]);
  useLive(changes, api.clock, watchChanges(change.data, isBlocked));
  useStream('customer', api, changes.onEvent);
  const goBack = useGoBack();
  const aiCallY = useRef(0);
  const photo = guide?.driver?.photo_url;
  const driver = (right: ReactNode) => guide ? (
    <Person
      photo={photo ? { uri: fileUrl(photo), label: `${guide.driver?.name} 기사님 사진` } : undefined} title={`${guide.driver?.name ?? trip.driver_name} 기사님`} right={right}
      sub={[trip.driver_rating ? `평점 ${trip.driver_rating.toFixed(1)}` : '', guide.driver ? (photo ? '타기 전에 얼굴을 확인해 주세요.' : '등록된 사진이 없어요.') : ''].filter(Boolean).join(' · ')}
    />
  ) : null;

  return (
    <MapPage
      title="승차 안내" subtitle={isHeld ? undefined : isBlocked ? '지금은 이동하지 마세요.' : '차량 번호를 확인하고 타세요.'}
      map={walk && !isBlocked ? (height) => (
        <View style={{ flex: 1 }}>
          <RideMap
            {...walk} car={freshCar} fit={hasLine ? 1 : 0} height={height}
            follow={{ me: sureMe, heading, isStill, cover: guidance ? cardHeight + 10 : 0, carName: isArrived || !car || !pickup ? '내 택시' : `오는 중 · ${distance(Math.round(metersBetween(car, pickup) / 10) * 10)}` }}
          />
          {guidance ? <FindCard guidance={guidance} walkSeconds={guide?.walk_seconds ?? null} carSeconds={carSeconds} isDenied={isDenied} isStill={isStill} top={top + CARD_TOP} onHeight={setCardHeight} /> : null}
        </View>
      ) : null} onBack={isBig ? () => setBig(false) : goBack} full={{ isOn: isBig, findY: () => aiCallY.current + photoY.current, onArea: setArea, sheet }} inset={SIDE} lowest={guidance ? top + CARD_TOP + cardHeight + QUICK_ROOM : undefined}
      quick={guide ? { label: 'AI 차량 찾기', image: AI_CALL, findY: () => aiCallY.current } : undefined}>
      {failure}
      {isBlocked && !isHeld && !isPending(change.data) ? <Note title="승차 지점이 막혔어요">배차는 그대로예요. 지금은 승차 지점으로 이동하지 말고 기다려 주세요. 풀리면 다시 안내할게요.</Note> : null}
      {!isHeld && !failure ? <Alternatives {...change} isBlocked={isBlocked} session={session} reload={changes.load} /> : null}
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={() => void store.load()} />
        </>
      ) : null}
      {guide ? (
        <>
          <Plate large={guidance?.kind === 'CAR_NEAR'} number={guide.vehicle.plate_number} about={[guide.vehicle.color, guide.vehicle.model, TAXI[guide.vehicle.taxi_type]].filter(Boolean).join(' · ')} />
          {note ? <Note title={note.title}>{note.body}</Note> : null}
          {photoRide === ride && !isHidden ? (
            <View style={styles.photo}>
              <Button
                kind="soft" title={PHOTO_BUTTON} label={`${PHOTO_BUTTON}. ${PHOTO_HINT}`}
                onPress={() => {
                  findCar.current();
                  setPhotoOpen(true);
                  sheet.current.open();
                }}
              />
              <Text accessible={false} importantForAccessibility="no" style={styles.hint}>{PHOTO_HINT}</Text>
            </View>
          ) : null}
          <CarPanel car={car} trip={failure ? { ...trip, driver_eta_seconds: null } : trip} isBlocked={isBlocked} onRefresh={async () => void (await Promise.all([recheck(), store.load()]))} />
        </>
      ) : null}
      {!isHeld && !failure ? <DriverMessages key={ride} callId={callId} session={session} tripId={trip.trip_id} driver={driver} /> : driver(null)}
      {!isHeld && !failure && !isBlocked && guide ? <ArrivalPanel session={session} callId={callId} proposalId={trip.proposal_id} recheck={recheck} /> : null}
      {isHeld || isBlocked ? null : (
        <Rows
          items={[
            ...(guide ? [['승차 지점', `${guide.pickup.name} ${guide.pickup.bay_name}`, 'pin'] as Row] : []),
            ...(guide?.sign_text ? [['표지판', guide.sign_text, 'info'] as Row] : []),
            ...(guide && guide.walk_seconds !== null ? [['걷는 시간', `약 ${Math.ceil(guide.walk_seconds / 60)}분`, 'walk'] as Row] : []),
            ...(trip.leave_at ? [['출발 권장', koreaTime(trip.leave_at), 'walk'] as Row] : []),
            ['승차 시각', koreaTime(trip.pickup_at), 'clock'],
            ...(trip.boarding_deadline_at ? [['승차 마감', koreaTime(trip.boarding_deadline_at), 'clock'] as Row] : []),
          ]}
        />
      )}
      {trip.party_pin && !isHeld && !isBlocked ? <Note title={`일행 PIN ${trip.party_pin}`}>기사님이 물어보면 이 번호를 알려 주세요.</Note> : null}
      {guide || isPhotoOpen ? (
        <View style={guide ? styles.ask : styles.gone} onLayout={({ nativeEvent: { layout } }) => (aiCallY.current = layout.y)}>
          <AiCall
            key={ride} callId={encodeURIComponent(callId)} ride={ride} latest={latest} findCar={findCar}
            street={isPhotoOpen ? { car: freshCar, me: sureMe, vehicle: [[vehicle.color, vehicle.model].filter(Boolean).join(' ') || '차량 번호', vehicle.plate_number], isBig, canOpen: !isHidden, area, onBig: setBig, onY: keepPhoto } : null}
          />
        </View>
      ) : null}
      {guide ? (
        <>
          <ShareLocation callId={encodeURIComponent(callId)} />
          <BenefitsLink callId={callId} />
        </>
      ) : isHeld ? null : error ? (
        <Rows
          items={[
            ...(trip.pickup && !isBlocked ? [['승차 지점', `${trip.pickup.name} ${trip.pickup.bay_name}`, 'pin'] as Row] : []),
            ['차량 번호', vehicle.plate_number, 'taxi'],
            ['차량', [vehicle.color, vehicle.model].filter(Boolean).join(' · ') || '확인 중', 'car'],
            ['기사님', trip.driver_name, 'user'],
          ]}
        />
      ) : (
        <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
      )}
      {trip.stops.length && !isHeld ? <Rows items={trip.stops.map((stop): Row => [`하차 · ${stop.name}`, stop.eta ? `${koreaTime(stop.eta)} 예정` : '시각 확인 중', 'pin'])} /> : null}
      {!isHeld && !failure ? <CallActions callId={callId} tripId={trip.trip_id} version={trip.state_version} onChange={recheck} /> : null}
    </MapPage>
  );
}

const styles = StyleSheet.create({
  photo: { gap: 8 },
  hint: { fontSize: size.note, lineHeight: 18, textAlign: 'center', color: color.sub },
  ask: { gap: 20 },
  gone: { display: 'none' },
});
