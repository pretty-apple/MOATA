import { Badge, Button, color, Icon, LinkRow, Note, Pair, PICTURES, size, Text } from '@moata/shared';
import * as Location from 'expo-location';
import { useFocusEffect, useIsFocused, useRouter } from 'expo-router';
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { BackHandler, Image, Platform, Pressable, StyleSheet, View } from 'react-native';
import { SafeAreaView, useSafeAreaInsets } from 'react-native-safe-area-context';

import { listTrips, won } from '../history/api';
import { koreaToday } from '../history/day';
import { useGps } from '../navigation/gps';
import type { LatLng, Position } from '../navigation/guide';
import { NavigationMap } from '../navigation/map';
import { SHEET_OVERLAP } from '../navigation/map-props';
import { Heading, Sheet } from '../navigation/parts';
import { Popup } from '../navigation/popup';
import { useForeground } from '../navigation/voice';
import { OfferCard } from '../offer/card';
import { DutyAction, DutyCard, STATUS } from '../shift/card';
import { blockReason } from '../shift/duty';
import { useDuty } from '../shift/provider';
import { listZones } from './api';
import { focusOf, nearestZone, type Zone } from './rules';
import { useRecommendation } from './watch';

const NO_LINE: LatLng[] = [];
const watchSlowly: NonNullable<Parameters<typeof useGps>[3]> = (onLocation, onError) =>
  Location.watchPositionAsync({ accuracy: Location.Accuracy.Balanced, timeInterval: 5000, distanceInterval: 10, mayShowUserSettingsDialog: false }, onLocation, onError);

// 영업을 쉬는 동안에는 따라다니지 않고 한 번만 읽는다
const readOnce: typeof watchSlowly = async (onLocation) => {
  onLocation(await Location.getCurrentPositionAsync({ accuracy: Location.Accuracy.Balanced }));
  return { remove: () => {} };
};

function useToday() {
  const [today, setToday] = useState<{ count: number; fare: number } | null>(null);
  useFocusEffect(useCallback(() => {
    let ended = false;
    listTrips(koreaToday(), 1).then(
      ({ trip_count, total_fare_krw }) => ended || setToday({ count: trip_count, fare: total_fare_krw }),
      () => ended || setToday(null),
    );
    return () => void (ended = true);
  }, []));
  return today;
}

function useZones() {
  const [zones, setZones] = useState<Zone[]>([]);
  useFocusEffect(useCallback(() => {
    let ended = false;
    listZones().then((items) => ended || setZones(items), () => {});
    return () => void (ended = true);
  }, []));
  return zones;
}

export function WaitingHome({ news, extra }: { news: ReactNode; extra: ReactNode }) {
  const router = useRouter();
  const { top } = useSafeAreaInsets();
  const { me, current, error, locationProblem } = useDuty().state;
  const { current: advice } = useRecommendation();
  const [open, setOpen] = useState(false);
  const [fit, setFit] = useState(0);
  const unfold = () => {
    setOpen(true);
    setFit((n) => n + 1);
  };
  const [height, setHeight] = useState<number>();
  const [position, setPosition] = useState<Position | null>(null);
  const [first, setFirst] = useState<LatLng | null>(null);
  const [center, setCenter] = useState<LatLng | null>(null);
  const focused = useIsFocused();
  const foreground = useForeground();
  const zones = useZones();
  const today = useToday();
  const isLocating = useRef(false); // '내 위치로 이동'을 누르고 새 위치를 기다리는 중
  const place = (next: Position) => {
    setPosition(next);
    setFirst((kept) => kept ?? next);
    if (!isLocating.current) return;
    isLocating.current = false;
    setCenter({ lat: next.lat, lng: next.lng });
  };
  const isOn = !!me?.shift;
  const moving = useGps(focused && foreground && isOn, place, true, watchSlowly);
  const still = useGps(focused && foreground && !isOn, place, true, readOnce);
  const gps = isOn ? moving : still;

  const accepted = advice?.status === 'ACCEPTED' ? advice : null;
  const active = (advice?.pickup_zone ?? nearestZone(zones, first))?.pickup_zone_id;
  const pins = useMemo(
    () => zones.filter((zone) => !zone.is_closed).map(({ pickup_zone_id, name, lat, lng }) => ({ name, lat, lng, active: pickup_zone_id === active })),
    [zones, active],
  );
  const focus = useMemo(() => focusOf(zones.filter((zone) => !zone.is_closed), first), [zones, first]);
  const car = position && { ...position, heading: position.heading ?? 0 };
  const blocked = !!me && !me.shift && !!blockReason(me);
  const hasTrip = !!current?.trip;
  const hasNews = !!news || !!error || !!locationProblem || blocked;
  useEffect(() => {
    if (hasNews || hasTrip) unfold();
  }, [hasNews, hasTrip]);

  const [leaving, setLeaving] = useState(false);
  const back = () => (router.canGoBack() ? router.back() : setLeaving(true));
  const locate = () => {
    if (position) setCenter({ lat: position.lat, lng: position.lng });
    if (position && isOn) return;
    isLocating.current = true;
    gps.retry();
  };
  return (
    <SafeAreaView edges={['bottom']} style={styles.screen}>
      <View style={styles.map} onLayout={({ nativeEvent }) => setHeight(nativeEvent.layout.height)}>
        <NavigationMap line={NO_LINE} stops={pins} car={car} follow={false} moveMs={300} height={height} focus={focus} center={center} />
        <View pointerEvents="box-none" style={[styles.top, { top: top + 8 }]}>
          <Round label="뒤로" onPress={back}><Image source={PICTURES.back} style={{ width: 10, height: 17 }} /></Round>
          <View pointerEvents="none" style={styles.fill} />
          <Round label="메뉴" onPress={() => router.push('/me')}>
            <View style={styles.menu}><View style={styles.line} /><View style={styles.line} /><View style={styles.line} /></View>
          </Round>
          <Round label={hasNews ? '알림, 확인할 것이 있어요' : '알림'} onPress={unfold}>
            <Icon name="bell" size={22} tint={color.ink} />
            {hasNews ? <View style={styles.dot} /> : null}
          </Round>
        </View>
        <View style={styles.locate}>
          <Round label="내 위치로 이동" onPress={locate}>
            <View style={styles.ring}><View style={styles.center} /></View>
          </Round>
        </View>
      </View>
      <Sheet
        compact={!open} fit={fit} footer={<DutyAction />}
        summary={(
          <>
            <View>
              <View style={styles.row}>
                <Text style={styles.label}>기사용</Text>
                {current ? <Badge text={STATUS[current.duty_status]} /> : null}
              </View>
              <Text accessibilityRole="header" style={styles.name}>{me ? `${me.name} 기사` : '기사님, 반가워요'}</Text>
            </View>
            <Pressable onPress={() => router.push('/history')} accessibilityRole="button" accessibilityLabel={`오늘 운행 ${today ? `${today.count}건, 누적 운임 ${won(today.fare)}` : '확인 중'}, 내역 보기`}>
              <View style={styles.row}>
                <Text style={styles.stat}>오늘 운행</Text>
                <Text maxFontSizeMultiplier={1.2} style={styles.count}>{today?.count ?? '-'}<Text maxFontSizeMultiplier={1.2} style={styles.unit}> 건</Text></Text>
              </View>
              <View style={styles.row}>
                <Text style={styles.stat}>누적 운임</Text>
                <Text maxFontSizeMultiplier={1.3} style={styles.fare}>{today ? won(today.fare) : '-'}</Text>
              </View>
            </Pressable>
            {news}
            <OfferCard />
            {accepted && !hasTrip ? (
              <LinkRow icon="pin" title={`${accepted.pickup_zone.name} 길 안내`} sub="수락한 추천 승차장으로 안내해요" onPress={() => router.push('/zone')} />
            ) : null}
            {gps.problem && !locationProblem ? <Note title="지도에 내 위치를 표시하지 못했어요">{gps.problem}</Note> : null}
          </>
        )}>
        <DutyCard />
        <LinkRow icon="pin" title="승차장 현황" sub="진입로별 혼잡도를 볼 수 있어요" onPress={() => router.push('/congestion')} />
        {extra}
      </Sheet>
      <LeaveApp visible={leaving && focused} isOnline={!!me?.shift} onClose={() => setLeaving(false)} />
    </SafeAreaView>
  );
}

const canExit = Platform.OS === 'android';

function LeaveApp({ visible, isOnline, onClose }: { visible: boolean; isOnline: boolean; onClose: () => void }) {
  const stay = <Button kind={canExit ? 'outline' : 'primary'} title="계속 있기" onPress={onClose} />;
  return (
    <Popup visible={visible} onClose={onClose}>
      <Heading title="앱을 나갈까요?" subtitle={`${isOnline ? '나가도 영업은 끝나지 않아요.' : '이전 화면이 없어요.'}${canExit ? '' : ' 휴대폰 홈으로 가면 나갈 수 있어요.'}`} />
      {canExit ? (
        <Pair left={stay}>
          <Button
            title="나가기"
            onPress={() => {
              onClose();
              BackHandler.exitApp();
            }}
          />
        </Pair>
      ) : stay}
    </Popup>
  );
}

function Round({ label, onPress, children }: { label: string; onPress: () => void; children: ReactNode }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={label} style={({ pressed }) => [styles.round, pressed ? { opacity: 0.8 } : null]}>
      {children}
    </Pressable>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: color.white },
  fill: { flex: 1 },
  map: { flex: 1, minHeight: 160 },
  top: { position: 'absolute', left: 16, right: 16, flexDirection: 'row', gap: 10 },
  round: { width: 48, height: 48, borderRadius: 24, alignItems: 'center', justifyContent: 'center', backgroundColor: color.white, boxShadow: `0px 2px 10px ${color.ink}26` },
  menu: { gap: 4 },
  line: { width: 18, height: 2, borderRadius: 1, backgroundColor: color.ink },
  dot: { position: 'absolute', top: 11, right: 12, width: 9, height: 9, borderRadius: 5, borderWidth: 1, borderColor: color.white, backgroundColor: color.primary },
  locate: { position: 'absolute', right: 16, bottom: SHEET_OVERLAP + 12 },
  ring: { width: 22, height: 22, borderRadius: 11, borderWidth: 2, borderColor: color.ink, alignItems: 'center', justifyContent: 'center' },
  center: { width: 8, height: 8, borderRadius: 4, backgroundColor: color.primary },
  row: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 12 },
  label: { fontSize: size.body, fontWeight: '800', color: color.primaryText },
  name: { marginTop: 4, fontSize: size.large, fontWeight: '800', letterSpacing: -0.6, color: color.ink },
  stat: { fontSize: size.lead, fontWeight: '600', color: color.sub },
  count: { fontSize: size.giant, lineHeight: 82, fontWeight: '800', letterSpacing: -2, color: color.primary },
  unit: { fontSize: size.title, letterSpacing: 0, color: color.ink },
  fare: { fontSize: size.title, fontWeight: '800', color: color.ink },
});
