import { Button, Failure } from '@moata/shared';
import { useEffect, useMemo, useReducer, useState } from 'react';
import { ScrollView, StyleSheet, Text, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { loadRoute, type Directions, type Trip } from './api';
import { useGps } from './gps';
import { carAt, distanceText, hasArrived, instructionText, legEnd, nextManeuver, type Maneuver } from './guide';
import { NavigationMap } from './map';
import { OVERVIEW_HEIGHT, SHEET_OVERLAP } from './map-props';
import { Details, Done, Handle, Heading, OffText, OutlineButton, Row, Sheet, Stats, StopCard, TabBar, Tip, TopBar } from './parts';
import { createRerouter } from './reroute';
import { arrivalTime, SEARCHING, startTrip, tripLine, tripReducer } from './trip';
import { useForeground, useVoice } from './voice';

const KOREA_MS = 9 * 3600_000;
const clock = (ms: number) => new Date(ms + KOREA_MS).toISOString().slice(11, 16);

const SYMBOLS = { left: '←', right: '→', uturn: '↩\uFE0E' };
const FORKS = { left: '↖\uFE0E', right: '↗\uFE0E', uturn: '↩\uFE0E' };

function symbol({ type, modifier }: Maneuver) {
  if (type === 'arrive') return '●';
  return (type === 'fork' ? FORKS : SYMBOLS)[modifier ?? 'right'];
}

export function Drive({ trip, route: firstRoute, onLeave }: { trip: Trip; route: Directions; onLeave: () => void }) {
  const [state, dispatch] = useReducer(tripReducer<Directions>, null, () => startTrip(firstRoute, trip.stops.length, {
    pickup: `${trip.pickup.name} ${trip.pickup.bay_name}`, ...Object.fromEntries(trip.stops.map((stop) => [stop.stop_id, stop.name])),
  }));
  const [guiding, setGuiding] = useState(false);
  const [wide, setWide] = useState(false);
  const [speed, setSpeed] = useState<number | null>(null);
  const [, refreshClock] = useReducer((count: number) => count + 1, 0);
  const { route, stage, guide, position, confirmedAt, say, stray, searching } = state;
  const foreground = useForeground();
  useVoice(say, foreground);
  const { stops, pickup } = trip;
  const finished = stage > stops.length;
  const arrived = !finished && hasArrived(route.maneuvers, guide.along, guide.legIndex);

  const gps = useGps(guiding && !finished && foreground && speed === null, (position) => dispatch({ type: 'move', position, now: Date.now() }));

  useEffect(() => dispatch({ type: 'restart', gps: speed === null }), [speed === null, foreground]);

  const [rerouter] = useState(() => createRerouter<Directions>({
    request: ({ stage, position }) => loadRoute(trip, stage, position!), dispatch,
  }));
  useEffect(() => {
    if (state.gps === (speed === null)) rerouter.update(state);
  }, [state]);
  useEffect(() => () => rerouter.stop(), []);

  useEffect(() => {
    if (!speed || finished || !foreground) return;
    const timer = setInterval(() => dispatch({ type: 'tick' }), 1000 / speed);
    return () => clearInterval(timer);
  }, [speed, finished, foreground]);

  useEffect(() => {
    if (finished || !foreground) return;
    const timer = setInterval(refreshClock, 10_000);
    return () => clearInterval(timer);
  }, [finished, foreground]);

  useEffect(() => {
    if (stage) setWide(!arrived);
  }, [stage, arrived]);

  const line = useMemo(() => tripLine(state), [route, stage > 0]);
  const pins = useMemo(() => (stage
    ? stops.map((stop, i) => ({ lat: stop.lat, lng: stop.lng, name: stop.name, order: stop.sequence, active: i === stage - 1 }))
    : [{ lat: pickup.lat, lng: pickup.lng, name: `${pickup.name} ${pickup.bay_name}`, active: true }]), [stops, pickup, stage]);

  if (finished) return <Finished trip={trip} confirmedAt={confirmedAt} onLeave={onLeave} />;

  const car = carAt(route, guide.along, position);
  const next = nextManeuver(route.maneuvers, guide.along, guide.legIndex);
  const left = Math.max(0, legEnd(route.maneuvers, guide.legIndex) - guide.along);
  const eta = (later = 0) =>
    clock(arrivalTime(route.legs, route.maneuvers, guide.along, guide.legIndex, guide.legIndex + later, Date.now()));
  const stop = stage ? stops[stage - 1] : null;
  const passenger = stop?.passengers[0].display_name;
  const place = stop ? stop.name : `${pickup.name} ${pickup.bay_name}`;
  const confirm = () => {
    setGuiding(true);
    dispatch({ type: 'confirm', leg: stage, at: Date.now() });
  };
  const begin = () => {
    setGuiding(true);
    setWide(true);
  };

  return (
    <SafeAreaView style={styles.screen}>
      <TopBar
        title={stage ? '운행 중' : '승차장으로 이동'} onBack={onLeave}
        tool={stage ? require('../../../assets/navigation/headset.png') : require('../../../assets/navigation/phone.png')}
        toolLabel={stage ? '고객센터' : '전화'}
      />
      <View style={wide ? styles.wideMap : styles.smallMap}>
        <NavigationMap line={line} stops={pins} car={car} follow={guiding && wide} moveMs={speed ? 1000 / speed : 1000} />
        {guiding && next && (wide || !arrived) ? (
          <View accessibilityLiveRegion="polite" style={styles.banner}>
            <Text accessible={false} style={styles.symbol}>{searching ? '↻' : symbol(next.maneuver)}</Text>
            <View style={styles.fill}>
              <Text style={styles.instruction}>{searching ? SEARCHING : arrived ? `${place}에 도착했어요` : instructionText(next.maneuver, next.metersLeft, next.then)}</Text>
              {!searching && next.maneuver.type !== 'arrive' && next.maneuver.name ? <Text style={styles.road}>{next.maneuver.name}</Text> : null}
            </View>
          </View>
        ) : null}
        <Text style={styles.credit}>© OpenStreetMap contributors · 실제 표지판과 신호 우선</Text>
      </View>
      <Sheet>
        {guiding ? <Handle open={!wide} onPress={() => setWide(!wide)} /> : <View style={styles.gap} />}
        {gps.problem ? (
          <View style={styles.problem}>
            <View style={styles.fill}><Failure>{gps.problem}</Failure></View>
            <Button small kind="soft" title="다시 시도" onPress={gps.retry} />
          </View>
        ) : null}
        {wide ? (
          <View style={styles.compact}>
            <Stats items={[['목적지', place], ['도착 예정', eta()], ['남은 거리', distanceText(left)]]} />
            {stop ? <Button title={`${passenger} 하차 확인`} onPress={confirm} /> : <View style={styles.actions}><OutlineButton title="승차장 도착" onPress={confirm} /></View>}
          </View>
        ) : null}
      </Sheet>
      {wide ? null : (
        <>
          <ScrollView style={styles.fill} contentContainerStyle={styles.body}>
            {stop ? (
              <>
                <Heading
                  title={arrived ? `${stop.name}에 도착했어요` : `${stop.name}으로 이동하고 있어요`}
                  subtitle={`${passenger} 님이 내리면 하차를 확인하세요.`}
                />
                <StopCard passenger={passenger!} code={stop.passengers[0].call_id} name={stop.name} count={stop.passengers.length} />
                {stage < stops.length ? <Text accessibilityRole="header" style={styles.section}>다음 목적지</Text> : null}
                {stops.slice(stage).map((later, i) => (
                  <Row
                    key={later.stop_id} icon={require('../../../assets/navigation/route.png')} title={later.name} strong={i === 0}
                    detail={`${later.passengers[0].display_name} · ${later.passengers.length}명`} right={`${eta(i + 1)} 예정`}
                  />
                ))}
              </>
            ) : (
              <>
                <Heading title={place} subtitle={`${trip.origin_name} · 승객 ${trip.passenger_count}명`} badge="배차 확정" />
                <Stats items={[['도착 예정', eta()], ['승차 시각', clock(Date.parse(trip.pickup_at))], ['남은 거리', distanceText(left)]]} />
                <Row
                  icon={require('../../../assets/navigation/users.png')} title={`일행 ${trip.party_count}팀`} strong right={`총 ${trip.passenger_count}명`}
                  detail={[...new Set(stops.flatMap((one) => one.passengers.map((p) => p.call_id)))].join(' · ')}
                />
                <Tip icon={require('../../../assets/navigation/note-pin.png')} title="지정된 칸에서 승객을 만나세요.">승차 지점이 바뀌면 다시 안내해 드려요.</Tip>
                <View style={styles.actions}>
                  <OutlineButton title="승차장 도착" onPress={confirm} />
                  <OffText title="배차 취소" />
                </View>
              </>
            )}
          </ScrollView>
          <View style={styles.footer}>
            {stop ? <View style={styles.fill}><Button title={`${passenger} 하차 확인`} onPress={confirm} /></View> : (
              <>
                <View style={styles.third}><Button kind="soft" title="상세 보기" disabled onPress={() => {}} /></View>
                <View style={styles.fill}><Button title="길 안내 시작" onPress={begin} /></View>
              </>
            )}
          </View>
        </>
      )}
      {__DEV__ && guiding ? (
        <View style={styles.simulator}>
          {([[null, 'GPS'], [0, '멈춤'], [1, '1배속'], [5, '5배속']] as const).map(([value, title]) => (
            <Button key={title} small kind={speed === value ? 'primary' : 'soft'} title={title} onPress={() => setSpeed(value)} />
          ))}
          <Button small kind={stray ? 'primary' : 'soft'} title="경로 벗어나기" disabled={speed === null} onPress={() => dispatch({ type: 'stray', on: !stray })} />
        </View>
      ) : null}
      <TabBar />
    </SafeAreaView>
  );
}

function Finished({ trip, confirmedAt, onLeave }: { trip: Trip; confirmedAt: number[]; onLeave: () => void }) {
  const [startedAt, ...droppedAt] = confirmedAt;
  const endedAt = droppedAt[droppedAt.length - 1];
  const last = trip.stops[trip.stops.length - 1];
  return (
    <SafeAreaView style={styles.screen}>
      <TopBar title="운행 종료" tool={require('../../../assets/navigation/receipt.png')} toolLabel="운행 내역" onBack={onLeave} />
      <ScrollView style={styles.fill} contentContainerStyle={[styles.body, styles.finished]}>
        <Heading title="모든 승객이 내렸어요" subtitle={`${trip.trip_id} · ${clock(startedAt)} 출발`} />
        <Stats
          items={[
            ['실제 운행', `${Math.round((endedAt - startedAt) / 60_000)}분`],
            ['하차 완료', `${droppedAt.length} / ${trip.passenger_count}명`], ['일행', `${trip.party_count}팀`],
          ]}
        />
        <Done items={trip.stops.map((stop, i) => ({ name: stop.name, passenger: stop.passengers[0].display_name, at: clock(droppedAt[i]) }))} />
        <Details items={[['출발지', trip.origin_name], ['최종 하차지', last.name], ['운행 종료 시각', clock(endedAt)]]} />
        <Tip icon={require('../../../assets/navigation/info.png')} title="운행을 마치면 요금을 정산해요." />
      </ScrollView>
      <View style={styles.footer}><View style={styles.fill}><Button title="운행 종료" onPress={onLeave} /></View></View>
      <TabBar />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: '#ffffff' },
  fill: { flex: 1 },
  third: { flex: 0.48 },
  smallMap: { height: OVERVIEW_HEIGHT },
  wideMap: { flex: 1 },
  gap: { height: SHEET_OVERLAP },
  banner: { position: 'absolute', top: 12, left: 12, right: 12, minHeight: 72, paddingHorizontal: 16, paddingVertical: 12, borderRadius: 16, backgroundColor: '#007d70', flexDirection: 'row', alignItems: 'center', gap: 14 },
  symbol: { minWidth: 32, fontSize: 30, fontWeight: '800', color: '#ffffff', textAlign: 'center' },
  instruction: { fontSize: 19, lineHeight: 26, fontWeight: '800', color: '#ffffff' },
  road: { marginTop: 2, fontSize: 14, fontWeight: '600', color: '#d3f3ea' },
  credit: { position: 'absolute', right: 8, bottom: 24, overflow: 'hidden', paddingHorizontal: 6, paddingVertical: 2, borderRadius: 6, backgroundColor: '#ffffffe6', fontSize: 10, color: '#526680' },
  problem: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 20, paddingBottom: 12 },
  compact: { paddingHorizontal: 20, paddingBottom: 12, gap: 12 },
  body: { paddingHorizontal: 21, paddingTop: 4, paddingBottom: 12, gap: 13 },
  finished: { paddingTop: 16 },
  section: { fontSize: 19, fontWeight: '800', color: '#122440' },
  actions: { flexDirection: 'row', gap: 12 },
  footer: { flexDirection: 'row', gap: 11, paddingHorizontal: 21, paddingVertical: 10 },
  simulator: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'center', gap: 8, paddingHorizontal: 20, paddingVertical: 6, borderTopWidth: 1, borderTopColor: '#e4eaf2' },
});
