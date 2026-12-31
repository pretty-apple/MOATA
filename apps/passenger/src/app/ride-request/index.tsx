import { Button, Choices, color, Failure, size, Text } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useMemo, useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';

import { useSession } from '../../features/auth/api';
import { decodePolyline } from '../../features/pickup/walk';
import { SavedPlaces } from '../../features/places/SavedPlaces';
import { BookingPane, BookingTime, useBooking } from '../../features/reservation/booking';
import { useCards } from '../../features/reservation/CardChoice';
import { ApplyFailure, useApply } from '../../features/ride-request/apply';
import { conditionsHref, readRideStart, type Place, type RideKind, type RideRoute } from '../../features/ride-request/handoff';
import { PlacePicker } from '../../features/ride-request/place-picker';
import { RideEstimates } from '../../features/ride-request/ride-estimates';
import { HeadcountChoice, SoloPane, useSoloCall } from '../../features/ride-request/solo-call';
import { RideMap } from '../../features/riding/map';
import { MapPage, useBack } from '../../features/riding/parts';

const LABEL = { origin: '출발지', destination: '목적지' };
type End = keyof typeof LABEL;
const KINDS = [['SOLO', '일반'], ['PARTY', '동승'], ['RESERVATION', '예약']] as const satisfies [RideKind, string][];

/** P02 출발지와 목적지를 고르고, 지도 위 시트에서 일반·동승·예약을 신청한다. */
export default function RideRequest() {
  const first = readRideStart(useLocalSearchParams());
  const { tokens, session } = useSession();
  return tokens ? <RideSheet key={JSON.stringify([session, first])} session={session} first={first} /> : null;
}

function RideSheet({ session, first }: { session: number; first: ReturnType<typeof readRideStart> }) {
  const router = useRouter();
  const [ends, setEnds] = useState<Record<End, Place | null>>({ origin: first.route?.origin ?? null, destination: first.route?.destination ?? null });
  const [picking, setPicking] = useState<End | null>(first.route ? null : 'origin');
  const [path, setPath] = useState({ route: '', polyline: '' });
  const [refused, setRefused] = useState({ route: '', reason: '' });
  const [kind, setKind] = useState<RideKind>(first.kind);
  const [headcount, setHeadcount] = useState<number>(first.headcount);

  const { origin, destination } = ends;
  const route: RideRoute | null = origin && destination ? { origin, destination } : null;
  const routeKey = JSON.stringify(route);
  const isSamePlace = !!route && route.origin.lat === route.destination.lat && route.origin.lng === route.destination.lng;
  const refusal = isSamePlace ? '출발지와 목적지가 같아요. 다른 곳을 골라 주세요.' : refused.route === routeKey ? refused.reason : '';

  const line = useMemo(() => (path.route === routeKey ? decodePolyline(path.polyline) : []), [path, routeKey]);

  const isRebooking = !!first.parentCallId;
  const canAsk = !picking && !isSamePlace;
  const choice = useCards();
  const applying = useApply(session);
  const solo = useSoloCall({ session, route, headcount, choice, applying });
  const booking = useBooking({ first, route: canAsk && kind === 'RESERVATION' ? route : null, headcount, choice, applying });

  const confirm = (end: End, place: Place) => {
    const next = { ...ends, [end]: place };
    setEnds(next);
    setPicking(next.origin ? (next.destination ? null : 'destination') : 'origin');
  };
  const goBack = () => {
    if (picking && route) setPicking(null);
    else if (picking === 'destination') setPicking('origin');
    else if (router.canGoBack()) router.back();
    else router.replace('/');
  };
  useBack(goBack);

  if (picking || !route)
    return (
      <PlacePicker
        key={picking} label={LABEL[picking ?? 'origin']} subtitle={picking === 'destination' && origin ? `출발지 · ${origin.name}` : undefined} start={ends[picking ?? 'origin']} near={origin ?? destination}
        canUseHere={picking === 'origin'} saved={(choose) => <SavedPlaces onChoose={choose} />} onConfirm={(place) => confirm(picking ?? 'origin', place)} onBack={goBack}
      />
    );

  const pins = [{ ...route.origin, order: 1, isMine: false }, { ...route.destination, order: 2, isMine: true }];
  return (
    <MapPage
      title={isRebooking ? '다시 예약하기' : '어디로 갈까요?'} map={(height) => <RideMap key={routeKey} line={line} pins={pins} car={null} fit={line.length ? 1 : 0} height={height} />} onBack={goBack}
      footer={
        <>
          <ApplyFailure applying={applying} route={route} />
          {kind === 'SOLO' ? <Button title="일반 호출 신청하기" busy={applying.busy} disabled={!!refusal || !solo.methodId} onPress={solo.apply} /> : null}
          {kind === 'PARTY' ? <Button title="같이 타기 설정하기" disabled={!!refusal || applying.busy} onPress={() => router.push(conditionsHref(route))} /> : null}
          {kind === 'RESERVATION' ? <Button title="예약하기" busy={applying.busy} disabled={!!refusal || !booking.isReady} onPress={booking.apply} /> : null}
        </>
      }>
      {isRebooking ? null : <Choices label="호출 방식" items={KINDS} value={kind} disabled={applying.busy} onChange={setKind} />}
      {isSamePlace ? null : <RideEstimates key={routeKey} route={route} kind={kind} onRefuse={(reason) => setRefused({ route: routeKey, reason })} onPath={(polyline) => setPath({ route: routeKey, polyline })} />}
      {kind === 'RESERVATION' ? <BookingTime booking={booking} busy={applying.busy} /> : null}
      <View style={styles.ends}>
        {(['origin', 'destination'] as const).map((end) => (
          <Pressable
            key={end} disabled={applying.busy || isRebooking} onPress={() => setPicking(end)} accessibilityRole="button" accessibilityLabel={`${LABEL[end]} ${route[end].name}`}
            style={[styles.end, end === 'destination' ? styles.second : null]}>
            <View style={[styles.dot, end === 'destination' ? styles.square : null]} />
            <View style={styles.place}>
              <Text style={styles.name}>{route[end].name}</Text>
              {route[end].address ? <Text style={styles.address}>{route[end].address}</Text> : null}
            </View>
            <Text style={styles.label}>{LABEL[end]}</Text>
          </Pressable>
        ))}
      </View>
      <Failure>{refusal}</Failure>
      {isRebooking ? null : <Button small kind="plain" title="출발지와 목적지 바꾸기" disabled={applying.busy} onPress={() => setEnds({ origin: destination, destination: origin })} />}
      {kind === 'PARTY' ? (
        <Text style={styles.address}>초대한 일행과 함께 타요. 다음 화면에서 일행과 조건을 확인한 뒤 신청해요.</Text>
      ) : (
        <HeadcountChoice value={headcount} busy={applying.busy} onChange={setHeadcount} />
      )}
      {kind === 'SOLO' ? <SoloPane solo={solo} choice={choice} busy={applying.busy} /> : null}
      {kind === 'RESERVATION' ? <BookingPane booking={booking} choice={choice} busy={applying.busy} /> : null}
    </MapPage>
  );
}

const styles = StyleSheet.create({
  ends: { paddingHorizontal: 14, borderWidth: 1, borderColor: color.border, borderRadius: 12, backgroundColor: color.field },
  end: { minHeight: 56, paddingVertical: 10, flexDirection: 'row', alignItems: 'center', gap: 12 },
  second: { borderTopWidth: 1, borderTopColor: color.line },
  dot: { width: 12, height: 12, borderRadius: 6, borderWidth: 3, borderColor: color.primary, backgroundColor: color.primary },
  square: { borderRadius: 3, borderWidth: 4, backgroundColor: color.white },
  label: { fontSize: size.note, fontWeight: '600', color: color.sub },
  place: { flex: 1, minWidth: 0, gap: 2 },
  name: { fontSize: size.item, fontWeight: '700', color: color.ink },
  address: { fontSize: size.note, color: color.sub },
});
