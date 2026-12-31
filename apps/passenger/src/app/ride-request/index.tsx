import { Button, color, Failure, size, Text } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useMemo, useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';

import { decodePolyline } from '../../features/pickup/walk';
import { SavedPlaces } from '../../features/places/SavedPlaces';
import { pickupZoneHref, reservationHref, type Place, type RideRoute } from '../../features/ride-request/handoff';
import { PlacePicker } from '../../features/ride-request/place-picker';
import { RideEstimates } from '../../features/ride-request/ride-estimates';
import { RideMap } from '../../features/riding/map';
import { MapPage, useBack } from '../../features/riding/parts';

const LABEL = { origin: '출발지', destination: '목적지' };
type End = keyof typeof LABEL;

/** P02 출발지와 목적지 */
export default function RideRequest() {
  const router = useRouter();
  const [ends, setEnds] = useState<Record<End, Place | null>>({ origin: null, destination: null });
  const [picking, setPicking] = useState<End | null>('origin');
  const [path, setPath] = useState({ route: '', polyline: '' });
  const [refused, setRefused] = useState({ route: '', reason: '' });
  const [isSolo, setIsSolo] = useState(false);

  const { origin, destination } = ends;
  const route: RideRoute | null = origin && destination ? { origin, destination } : null;
  const routeKey = JSON.stringify(route);
  const isSamePlace = !!route && route.origin.lat === route.destination.lat && route.origin.lng === route.destination.lng;
  const refusal = isSamePlace ? '출발지와 목적지가 같아요. 다른 곳을 골라 주세요.' : refused.route === routeKey ? refused.reason : '';

  const line = useMemo(() => (path.route === routeKey ? decodePolyline(path.polyline) : []), [path, routeKey]);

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
      title="어디로 갈까요?" map={(height) => <RideMap key={routeKey} line={line} pins={pins} car={null} fit={line.length ? 1 : 0} height={height} />} onBack={goBack}
      footer={<Button title={isSolo ? '일반 호출 시작하기' : '같이 타기 시작하기'} disabled={!!refusal} onPress={() => router.push(pickupZoneHref(route, isSolo))} />}>
      <View style={styles.ends}>
        {(['origin', 'destination'] as const).map((end) => (
          <Pressable
            key={end} onPress={() => setPicking(end)} accessibilityRole="button" accessibilityLabel={`${LABEL[end]} ${route[end].name}`}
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
      <Button small kind="plain" title="출발지와 목적지 바꾸기" onPress={() => setEnds({ origin: destination, destination: origin })} />
      <Failure>{refusal}</Failure>
      {isSamePlace ? null : <RideEstimates key={routeKey} route={route} isSolo={isSolo} onChoose={setIsSolo} onRefuse={(reason) => setRefused({ route: routeKey, reason })} onPath={(polyline) => setPath({ route: routeKey, polyline })} />}
      <Button kind="outline" title="오늘 탈 시각 예약하기" disabled={!!refusal} onPress={() => router.push(reservationHref(route))} />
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
