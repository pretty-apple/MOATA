import { Button, color, Failure, Screen, size, Text } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';

import { SavedPlaces } from '../../features/places/SavedPlaces';
import { pickupZoneHref, reservationHref, type Place, type RideRoute } from '../../features/ride-request/handoff';
import { PlaceSearch } from '../../features/ride-request/place-search';
import { RideEstimates } from '../../features/ride-request/ride-estimates';

const LABEL = { origin: '출발지', destination: '목적지' };
type End = keyof typeof LABEL;

/** P02 출발지와 목적지 */
export default function RideRequest() {
  const router = useRouter();
  const [ends, setEnds] = useState<Record<End, Place | null>>({ origin: null, destination: null });
  const [finding, setFinding] = useState<End | null>('origin');
  const [refused, setRefused] = useState({ route: '', reason: '' });
  const [isSolo, setIsSolo] = useState(false);

  const { origin, destination } = ends;
  const route: RideRoute | null = origin && destination ? { origin, destination } : null;
  const routeKey = JSON.stringify(route);
  const isSamePlace = !!route && route.origin.lat === route.destination.lat && route.origin.lng === route.destination.lng;
  const refusal = isSamePlace ? '출발지와 목적지가 같아요. 다른 곳을 골라 주세요.' : refused.route === routeKey ? refused.reason : '';

  const choose = (end: End, place: Place) => {
    const next = { ...ends, [end]: place };
    setEnds(next);
    setFinding(next.origin ? (next.destination ? null : 'destination') : 'origin');
  };

  return (
    <Screen
      title="어디로 갈까요?" onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}
      footer={
        <>
          <Button title={isSolo ? '일반 호출 시작하기' : '같이 타기 시작하기'} disabled={!route || !!refusal} onPress={() => route && router.push(pickupZoneHref(route, isSolo))} />
          <Button kind="outline" title="오늘 탈 시각 예약하기" disabled={!route || !!refusal} onPress={() => route && router.push(reservationHref(route))} />
        </>
      }>
      <View style={styles.ends}>
        {(['origin', 'destination'] as const).map((end) => (
          <Pressable
            key={end} onPress={() => setFinding(finding === end ? null : end)} accessibilityRole="button" accessibilityLabel={`${LABEL[end]} ${ends[end]?.name ?? '고르기'}`}
            aria-expanded={finding === end} style={[styles.end, end === 'destination' ? styles.second : null]}>
            <View style={[styles.dot, end === 'destination' ? styles.square : null]} />
            <View style={styles.place}>
              <Text style={ends[end] ? styles.name : styles.empty}>{ends[end]?.name ?? `${LABEL[end]}를 골라 주세요`}</Text>
              {ends[end]?.address ? <Text style={styles.address}>{ends[end].address}</Text> : null}
            </View>
            <Text style={[styles.label, finding === end ? { color: color.primaryText } : null]}>{LABEL[end]}</Text>
          </Pressable>
        ))}
      </View>
      {route ? <Button small kind="plain" title="출발지와 목적지 바꾸기" onPress={() => setEnds({ origin: destination, destination: origin })} /> : null}
      {finding ? <PlaceSearch key={finding} label={LABEL[finding]} canUseHere={finding === 'origin'} onChoose={(place) => choose(finding, place)} /> : null}
      {finding ? <SavedPlaces onChoose={(place) => choose(finding, place)} /> : null}
      <Failure>{refusal}</Failure>
      {route && !isSamePlace ? <RideEstimates key={routeKey} route={route} isSolo={isSolo} onChoose={setIsSolo} onRefuse={(reason) => setRefused({ route: routeKey, reason })} /> : null}
    </Screen>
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
  empty: { fontSize: size.item, color: color.sub },
  address: { fontSize: size.note, color: color.sub },
});
