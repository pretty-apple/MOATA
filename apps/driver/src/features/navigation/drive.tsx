import { Badge, Button, color, Failure, Hero, LinkRow, Note, Pair, Rows, size, Stops, Text } from '@moata/shared';
import { useEffect, useMemo, useReducer, useState } from 'react';
import { ScrollView, StyleSheet, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { MainBar } from '../entry/main-bar';
import { loadRoute, type Directions, type Trip } from './api';
import { useGps } from './gps';
import { carAt, distanceText, hasArrived, legEnd, nextManeuver } from './guide';
import { Banner, GuideMap } from './guide-map';
import { clock, Distance, Heading, Sheet, Stats, StopCard, TopBar } from './parts';
import { createRerouter } from './reroute';
import { arrivalTime, startTrip, tripLine, tripReducer } from './trip';
import { useForeground, useVoice } from './voice';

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
    <SafeAreaView edges={['bottom']} style={styles.screen}>
      <GuideMap line={line} stops={pins} car={car} follow={guiding && wide} moveMs={speed ? 1000 / speed : 1000} onBack={onLeave}>
        {guiding && next && (wide || !arrived) ? <Banner next={next} searching={searching} arrivedAt={arrived ? place : null} /> : null}
      </GuideMap>
      <Sheet
        guiding={guiding} wide={wide} onWide={setWide}
        footer={(
          <>
            {gps.problem ? (
              <View style={styles.problem}>
                <View style={styles.fill}><Failure>{gps.problem}</Failure></View>
                <Button small kind="soft" title="다시 시도" onPress={gps.retry} />
              </View>
            ) : null}
            {stop ? <Button title={`${passenger} 하차 확인`} onPress={confirm} /> : wide ? <Button title="승차장 도착" onPress={confirm} /> : (
              <Pair even left={<Button kind="outline" title="승차장 도착" onPress={confirm} />}><Button title="길 안내 시작" onPress={begin} /></Pair>
            )}
          </>
        )}>
        {wide ? <Stats items={[['목적지', place], ['도착 예정', eta()], ['남은 거리', distanceText(left)]]} /> : stop ? (
          <>
            <Heading label="운행 중" title={arrived ? `${stop.name}에 도착했어요` : `${stop.name}으로 이동하고 있어요`} subtitle={`${passenger} 님이 내리면 하차를 확인하세요.`} />
            <StopCard passenger={passenger!} code={stop.passengers[0].call_id} name={stop.name} count={stop.passengers.length} order={stage} />
            {stage < stops.length ? <Text accessibilityRole="header" style={styles.section}>다음 하차</Text> : null}
            <Stops
              items={stops.slice(stage).map((later, i) => ({
                key: later.stop_id, time: eta(i + 1), title: later.name, right: <Text style={styles.side}>{later.passengers[0].display_name} · {later.passengers.length}명</Text>,
              }))}
            />
          </>
        ) : (
          <>
            <View style={styles.goal}>
              <View style={styles.place}><Heading label="승차장으로 이동" title={place} subtitle={trip.origin_name} /></View>
              <View style={styles.far}><View><Badge text="배차 확정" /></View><Distance text={distanceText(left)} /></View>
            </View>
            <Stats items={[['승차 시각', clock(Date.parse(trip.pickup_at))], ['도착 예정', eta()]]} />
            <LinkRow
              icon="people" title={`일행 ${trip.party_count}팀`} right={`총 ${trip.passenger_count}명`}
              sub={[...new Set(stops.flatMap((one) => one.passengers.map((p) => p.call_id)))].join(' · ')}
            />
          </>
        )}
      </Sheet>
      {__DEV__ && guiding ? (
        <View style={styles.simulator}>
          {([[null, 'GPS'], [0, '멈춤'], [1, '1배속'], [5, '5배속']] as const).map(([value, title]) => (
            <Button key={title} small kind={speed === value ? 'primary' : 'soft'} title={title} onPress={() => setSpeed(value)} />
          ))}
          <Button small kind={stray ? 'primary' : 'soft'} title="경로 벗어나기" disabled={speed === null} onPress={() => dispatch({ type: 'stray', on: !stray })} />
        </View>
      ) : null}
    </SafeAreaView>
  );
}

function Finished({ trip, confirmedAt, onLeave }: { trip: Trip; confirmedAt: number[]; onLeave: () => void }) {
  const [startedAt, ...droppedAt] = confirmedAt;
  const endedAt = droppedAt[droppedAt.length - 1];
  const last = trip.stops[trip.stops.length - 1];
  return (
    <SafeAreaView style={styles.screen}>
      <TopBar title="운행 종료" onBack={onLeave} />
      <ScrollView style={styles.fill} contentContainerStyle={styles.body}>
        <Hero title="모든 승객이 내렸어요" sub="실제 운행" value={`${Math.round((endedAt - startedAt) / 60_000)}`} unit="분" />
        <Stops
          items={[
            { key: 'pickup', time: clock(startedAt), title: trip.origin_name, right: <Text style={styles.side}>출발지</Text> },
            ...trip.stops.map((stop, i) => ({
              key: stop.stop_id, time: clock(droppedAt[i]), title: stop.name, right: <Text style={styles.side}>{stop.passengers[0].display_name}{stop === last ? ' · 최종 하차지' : ' 하차'}</Text>,
            })),
          ]}
        />
        <Rows items={[['하차 완료', `${droppedAt.length} / ${trip.passenger_count}명`, 'checked'], ['일행', `${trip.party_count}팀`, 'people'], ['운행 종료 시각', clock(endedAt), 'clock']]} />
        <Note title="운행을 마치면 요금을 정산해요." />
      </ScrollView>
      <View style={styles.footer}><Button title="운행 종료" onPress={onLeave} /></View>
      <MainBar active="운행" disabled />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: color.white },
  fill: { flex: 1, minWidth: 0 },
  problem: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  goal: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'flex-start', columnGap: 12 },
  place: { flexGrow: 1, flexShrink: 1, flexBasis: 130 },
  far: { marginLeft: 'auto', alignItems: 'flex-end' },
  body: { paddingHorizontal: 20, paddingVertical: 16, gap: 18 },
  section: { fontSize: size.lead, fontWeight: '800', color: color.ink },
  side: { flexShrink: 1, maxWidth: '45%', fontSize: size.text, textAlign: 'right', color: color.sub },
  footer: { paddingHorizontal: 16, paddingVertical: 10 },
  simulator: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'center', gap: 8, paddingHorizontal: 20, paddingVertical: 6, borderTopWidth: 1, borderTopColor: color.line },
});
