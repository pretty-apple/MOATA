import { Badge, Button, color, Done, Failure, Hero, LinkRow, Note, Pair, Person, Rows, size, Stops, Text } from '@moata/shared';
import { useEffect, useMemo, useState, type ComponentProps, type ReactNode } from 'react';
import { KeyboardAvoidingView, Modal, Pressable, ScrollView, StyleSheet, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { MainBar } from '../entry/main-bar';
import { carAt, distanceText, hasArrived, legEnd, nextManeuver, type Position } from '../navigation/guide';
import { Banner, GuideMap } from '../navigation/guide-map';
import type { MapStop } from '../navigation/map-props';
import { clock, Distance, Heading, Progress, Sheet, Stats, StopCard, TopBar } from '../navigation/parts';
import { Popup } from '../navigation/popup';
import { exitsOf } from './early';
import { EarlyForm } from './early-form';
import { routeLine, secondsTo } from './guidance';
import { MeterField } from './inputs';
import { alightings, canArrive, closedMeter, dropoffs, headcount, isBoarded, isNearPickup, lastAlightedAt, meterProblem, names, parties, people, type Party, type Passenger, type Stop, type Trip } from './rules';
import type { useGuidance } from './use-guidance';

const UNKNOWN = '-';

type Guided = { guidance: ReturnType<typeof useGuidance> };
type Common = { trip: Trip; busy: boolean; error: string; onLeave: () => void };

const at = (iso: string | null) => (iso ? clock(Date.parse(iso)) : UNKNOWN);
const pickupName = ({ pickup, entrance_name }: Trip) => (pickup ? `${pickup.name} ${pickup.bay_name}` : entrance_name ?? '승차 지점');

type Frame = { title: string; onLeave: () => void; children: ReactNode; footer: ReactNode; error?: string };

export function Page({ title, onLeave, children, footer, error = '' }: Frame) {
  return (
    <SafeAreaView style={styles.screen}>
      <TopBar title={title} onBack={onLeave} />
      <ScrollView style={styles.fill} contentContainerStyle={styles.body} keyboardShouldPersistTaps="handled">{children}</ScrollView>
      <View style={styles.footer}>
        <Failure>{error}</Failure>
        {footer}
      </View>
      <MainBar active="운행" disabled />
    </SafeAreaView>
  );
}

export function etaOf({ state }: Guided['guidance'], stopId: string) {
  const seconds = secondsTo(state, stopId);
  return seconds === null ? UNKNOWN : clock(Date.now() + seconds * 1000);
}

type MapPageProps = Guided & {
  onLeave: () => void; pins: MapStop[]; place: string; onlyThisLeg: boolean;
  wide: boolean; onWide: (wide: boolean) => void; notice?: string; error: string; children: ReactNode; footer: ReactNode;
};

export function MapPage({ guidance, onLeave, pins, place, onlyThisLeg, wide, onWide, notice, error, children, footer }: MapPageProps) {
  const { state, position, guiding, gps, routeProblem } = guidance;
  const line = useMemo(() => (state ? routeLine(state, onlyThisLeg) : []), [state?.route, state?.guide.legIndex, onlyThisLeg]);
  const next = state && nextManeuver(state.route.maneuvers, state.guide.along, state.guide.legIndex);
  const arrived = isAtStop(guidance);
  const car = state ? carAt(state.route, state.guide.along, state.position) : position && { ...position, heading: position.heading ?? 0 };
  const problem = gps.problem || notice || routeProblem;
  return (
    <SafeAreaView edges={['bottom']} style={styles.screen}>
      <GuideMap line={line} stops={pins} car={car} follow={guiding && wide} moveMs={1000} onBack={onLeave}>
        {guiding && next && (wide || !arrived) ? <Banner next={next} searching={state.searching} arrivedAt={arrived ? place : null} /> : null}
      </GuideMap>
      <Sheet
        guiding={guiding} wide={wide} onWide={onWide}
        footer={(
          <>
            {problem ? (
              <View style={styles.problem}>
                <View style={styles.fill}>{gps.problem ? <Failure>{problem}</Failure> : <Text accessibilityLiveRegion="polite" style={styles.notice}>{problem}</Text>}</View>
                {gps.problem ? <Button small kind="soft" title="다시 시도" onPress={gps.retry} /> : null}
              </View>
            ) : null}
            <Failure>{error}</Failure>
            {footer}
          </>
        )}>
        {children}
      </Sheet>
    </SafeAreaView>
  );
}

export const isAtStop = ({ state }: Guided['guidance']) => state !== null && hasArrived(state.route.maneuvers, state.guide.along, state.guide.legIndex);

function ViaRow({ via }: { via: Trip['via'] }) {
  return via ? <LinkRow icon="pin" title={via.name} sub={via.is_passed ? '이미 들렀어요' : '하차지로 가기 전에 들러요'} right="경유지" /> : null;
}

function ViaCheck({ via, busy, onVia }: { via: Trip['via']; busy: boolean; onVia: () => void }) {
  const [asking, setAsking] = useState(false);
  if (!via || via.is_passed) return <ViaRow via={via} />;
  return (
    <View>
      <ViaRow via={via} />
      <View style={styles.links}>
        {asking ? (
          <>
            <LinkText title="아직이에요" disabled={busy} onPress={() => setAsking(false)} />
            <LinkText title="네, 경유지 안내를 끝낼게요" disabled={busy} onPress={onVia} />
          </>
        ) : <LinkText title="경유지 들렀어요" disabled={busy} onPress={() => setAsking(true)} />}
      </View>
    </View>
  );
}

export function leftOf({ state }: Guided['guidance']) {
  return state ? distanceText(Math.max(0, legEnd(state.route.maneuvers, state.guide.legIndex) - state.guide.along)) : UNKNOWN;
}

export function ArriveScreen({ trip, active, busy, error, onLeave, guidance, onArrive }: Common & Guided & { active: boolean; onArrive: (position: Position) => void }) {
  const [wide, setWide] = useState(guidance.guiding);
  const place = pickupName(trip);
  const pickup = trip.stops.find((s) => s.kind === 'PICKUP');
  const { position } = guidance;
  const ready = canArrive(position, Date.now());
  const near = isNearPickup(trip, position, Date.now());
  const [later, setLater] = useState(false);
  useEffect(() => {
    if (ready && !near) setLater(false);
  }, [ready, near]);
  const groups = parties(trip);
  const count = headcount(trip, people(trip));
  const eta = pickup ? etaOf(guidance, pickup.stop_id) : UNKNOWN;
  const pins = useMemo(() => (pickup ? [{ lat: pickup.lat, lng: pickup.lng, name: place, active: true }] : []), [pickup?.lat, pickup?.lng, place]);
  const arriveButton = (kind: 'primary' | 'outline') => (
    <Button kind={kind} title={busy ? '도착 확인 중' : '승차장 도착'} disabled={!ready || busy} onPress={() => canArrive(position, Date.now()) && onArrive(position)} />
  );
  return (
    <>
      <MapPage
        guidance={guidance} onLeave={onLeave} place={place} onlyThisLeg pins={pins}
        wide={wide} onWide={setWide} notice={ready ? undefined : 'GPS 신호를 찾는 중'} error={error}
        footer={wide ? arriveButton('primary') : (
          <Pair even left={arriveButton('outline')}>
            <Button
              title={guidance.guiding ? '길 안내 보기' : '길 안내 시작'} disabled={!guidance.state}
              onPress={() => {
                if (!guidance.guiding) guidance.begin();
                setWide(true);
              }}
            />
          </Pair>
        )}>
        {wide ? <Stats items={[['목적지', trip.pickup?.bay_name ?? place], ['도착 예정', eta], ['남은 거리', leftOf(guidance)]]} /> : (
          <>
            <View style={styles.goal}>
              <View style={styles.place}><Heading label="승차장으로 이동" title={place} subtitle={trip.entrance_name ? `${trip.entrance_name}\n남은 거리` : '남은 거리'} /></View>
              <View style={styles.far}><View><Badge text="배차 확정" /></View>{guidance.state ? <Distance text={leftOf(guidance)} /> : <Text style={styles.side}>찾는 중</Text>}</View>
            </View>
            <Stats items={[['승차 시각', at(trip.pickup_at)], ['도착 예정', eta]]} />
            <LinkRow
              icon="people" title={`일행 ${groups.length}팀`} right={`총 ${count}명`}
              sub={groups.map(({ order, members }) => `일행 ${order}(${headcount(trip, members)}명)`).join(' · ')}
            />
          </>
        )}
      </MapPage>
      <Popup visible={active && near && !later} onClose={() => setLater(true)}>
        <Heading label="승차장 근처예요" title={`${place}에 도착했나요?`} subtitle="도착을 확인하면 일행별로 탑승을 확인할 수 있어요." />
        <Rows items={[['일행', `${groups.length}팀 · ${count}명`, 'people'], ['승차 시각', at(trip.pickup_at), 'clock']]} />
        <Failure>{error}</Failure>
        <Pair left={<Button kind="outline" title="아직이에요" disabled={busy} onPress={() => setLater(true)} />}>
          <Button title="도착했어요" busy={busy} disabled={!ready} onPress={() => canArrive(position, Date.now()) && onArrive(position)} />
        </Pair>
      </Popup>
    </>
  );
}

const STATES: Record<Passenger['status'], ComponentProps<typeof Badge>> = {
  WAITING: { text: '이동 중', tone: 'plain' },
  CHECKED_IN: { text: '체크인' },
  PIN_VERIFIED: { text: 'PIN 확인' },
  RECHECK: { text: '다시 확인', tone: 'bad' },
  BOARDED: { text: '탑승 완료' },
  ALIGHTED: { text: '하차 완료', tone: 'plain' },
};

export function BoardScreen({ trip, error, onLeave, onOpen }: Common & { onOpen: (party: Party) => void }) {
  const all = people(trip);
  const total = headcount(trip, all);
  const boarded = headcount(trip, all.filter(isBoarded));
  const stops = dropoffs(trip);
  const goingTo = (p: Passenger) => stops.find((s) => s.passengers.some((one) => one.participant_id === p.participant_id))?.name ?? UNKNOWN;
  return (
    <Page title="탑승 확인" onLeave={onLeave} error={error} footer={<View style={styles.waiting}><Text style={styles.waitingText}>승객 확인 중</Text></View>}>
      <Hero title="탑승 완료" sub={'차에 오른 승객만\n탑승을 확인해 주세요.'} value={`${boarded}`} unit={`/ ${total}명`} label={`탑승 완료 ${total}명 중 ${boarded}명`} />
      <Progress value={boarded / total} />
      <Heading title="한 명씩 확인해 주세요" subtitle={`${pickupName(trip)} · ${at(trip.pickup_at)} 출발 예정`} />
      {parties(trip).map((party) => {
        const isDone = party.members.every(isBoarded);
        return (
          <Pressable
            key={party.callId} onPress={() => onOpen(party)} accessibilityRole="button" accessibilityLabel={`일행 ${party.order} ${headcount(trip, party.members)}명 탑승 확인`}
            style={({ pressed }) => [styles.party, pressed ? { opacity: 0.7 } : null]}>
            <View style={styles.partyRow}>
              <Text style={styles.partyName}>일행 {party.order} <Text style={styles.partyCount}>{headcount(trip, party.members)}명</Text></Text>
              {isDone ? <Done text="확인 완료" /> : <Text style={styles.open}>탑승 확인</Text>}
            </View>
            {party.members.map((p) => (
              <Person key={p.participant_id} mark={[...p.display_name][0]} title={p.display_name} sub={goingTo(p)} isMe={p.status === 'CHECKED_IN' || p.status === 'PIN_VERIFIED'} right={<Badge {...STATES[p.status]} />} />
            ))}
          </Pressable>
        );
      })}
      <Note title="체크인은 승차장 도착을 뜻해요." />
    </Page>
  );
}

export function EmptyScreen({ trip, onLeave }: Common) {
  return (
    <Page title="탑승 확인" onLeave={onLeave} footer={<Button title="운행 시작" disabled onPress={() => {}} />}>
      <Heading title="탑승한 승객이 없어요" subtitle="배차 취소를 기다리고 있어요" />
      <Rows items={[['승차 지점', pickupName(trip), 'pin']]} />
    </Page>
  );
}

export function DepartScreen({ trip, busy, error, onLeave, guidance, onStart }: Common & Guided & { onStart: () => void }) {
  const count = headcount(trip, people(trip));
  const stops = dropoffs(trip);
  const seconds = secondsTo(guidance.state, stops.at(-1)?.stop_id);
  return (
    <Page title="출발 확인" onLeave={onLeave} error={error} footer={<Button title="운행 시작" busy={busy} onPress={onStart} />}>
      <Hero title="모두 탑승했어요" sub={pickupName(trip)} value={`${count}`} unit={`/ ${count}명`} label={`탑승 ${count}명 중 ${count}명`} />
      <Progress value={1} />
      <Stats items={[['하차 지점', `${stops.length}곳`], ['예상 시간', seconds === null ? UNKNOWN : `${Math.max(1, Math.round(seconds / 60))}분`]]} />
      <ViaRow via={trip.via} />
      <View style={styles.part}>
        <Text accessibilityRole="header" style={styles.section}>하차 순서</Text>
        <Stops items={stops.map((stop, i) => ({ key: stop.stop_id, time: etaOf(guidance, stop.stop_id), title: stop.name, right: <Text style={styles.side}>{names(stop.passengers)} · 하차 {i + 1}</Text> }))} />
      </View>
      <Note title="출발하면 탑승 명단이 확정돼요." />
    </Page>
  );
}

type DropProps = Common & Guided & { stop: Stop; party: Party; onAlight: (stop: Stop, party: Party, meter: number) => void; onInterrupt: () => void; onVia: () => void };

export function DropScreen({ trip, stop, party, busy, error, onLeave, guidance, onAlight, onInterrupt, onVia }: DropProps) {
  const arrived = isAtStop(guidance);
  const [wide, setWide] = useState(!arrived);
  const turn = `${stop.stop_id}/${party.callId}`;
  const [askedTurn, setAskedTurn] = useState('');
  const asking = askedTurn === turn;
  const [early, setEarly] = useState(false);
  const send = (meter: number) => onAlight(stop, party, meter);
  useEffect(() => setWide(!arrived), [arrived]);
  const closed = closedMeter(trip);
  const stops = dropoffs(trip);
  const who = names(party.members);
  const pins = useMemo(
    () => [
      ...(trip.via && !trip.via.is_passed ? [{ ...trip.via, active: false }] : []),
      ...stops.map((one, i) => ({ lat: one.lat, lng: one.lng, name: one.name, order: i + 1, active: one.stop_id === stop.stop_id })),
    ],
    [trip, stop.stop_id],
  );
  const groupOf = (callId: string) => parties(trip).find((one) => one.callId === callId)!;
  const later = stops.slice(stops.indexOf(stop)).flatMap((one) =>
    [...new Set(one.passengers.filter(isBoarded).map((p) => p.call_id))]
      .filter((callId) => one !== stop || callId !== party.callId)
      .map((callId) => ({ stop: one, order: groupOf(callId).order, members: one.passengers.filter((p) => isBoarded(p) && p.call_id === callId) })));
  const button = <Button title="하차 확인" busy={busy} onPress={() => (closed === null ? setAskedTurn(turn) : send(closed))} />;
  const links = (
    <View style={styles.links}>
      {exitsOf(trip).length ? <LinkText title="다른 승객이 먼저 내려요" disabled={busy} onPress={() => setEarly(true)} /> : null}
      <LinkText title="운행 중단" danger disabled={busy} onPress={onInterrupt} />
    </View>
  );
  return (
    <>
      <MapPage
        guidance={guidance} onLeave={onLeave} pins={pins} place={stop.name} onlyThisLeg={false} wide={wide} onWide={setWide} error={asking || early ? '' : error}
        footer={<>{button}{links}</>}>
        {wide ? (
          <>
            <Stats items={[['목적지', stop.name], ['도착 예정', etaOf(guidance, stop.stop_id)], ['남은 거리', leftOf(guidance)]]} />
            <ViaCheck via={trip.via} busy={busy} onVia={onVia} />
          </>
        ) : (
          <>
            <Heading label="운행 중" title={arrived ? `${stop.name}에 도착했어요` : `${stop.name}으로 이동하고 있어요`} subtitle={`${who} 님이 내리면 하차를 확인하세요.`} />
            <StopCard passenger={who} code={`일행 ${party.order}`} name={stop.name} count={party.members.length} order={stops.indexOf(stop) + 1} />
            <ViaCheck via={trip.via} busy={busy} onVia={onVia} />
            {later.length ? <Text accessibilityRole="header" style={styles.section}>다음 하차</Text> : null}
            {later.length ? (
              <Stops
                items={later.map((one) => ({
                  key: `${one.stop.stop_id}/${one.order}`, time: one.stop === stop ? '같은 곳' : etaOf(guidance, one.stop.stop_id), title: one.stop.name,
                  right: <Text style={styles.side}>일행 {one.order} · {names(one.members)}</Text>,
                }))}
              />
            ) : null}
          </>
        )}
      </MapPage>
      <MeterForm
        key={turn} visible={asking} last={trip.meter_total_krw} who={`일행 ${party.order} · ${who}`} busy={busy} error={error}
        onClose={() => setAskedTurn('')} onSend={send}
      />
      {early ? <EarlyForm trip={trip} busy={busy} error={error} onClose={() => setEarly(false)} onSend={onAlight} /> : null}
    </>
  );
}

function LinkText({ title, danger, disabled, onPress }: { title: string; danger?: boolean; disabled: boolean; onPress: () => void }) {
  return (
    <Pressable onPress={onPress} disabled={disabled} accessibilityRole="button" accessibilityLabel={title} accessibilityState={{ disabled }} style={[styles.link, disabled ? { opacity: 0.45 } : null]}>
      <Text style={[styles.linkText, danger ? { color: color.bad } : null]}>{title}</Text>
    </Pressable>
  );
}

type MeterProps = { visible: boolean; last: number | null; who: string; busy: boolean; error: string; onClose: () => void; onSend: (meter: number) => void };

function MeterForm({ visible, last, who, busy, error, onClose, onSend }: MeterProps) {
  const [text, setText] = useState('');
  const problem = meterProblem(text, last);
  const close = () => {
    if (!busy) onClose();
  };
  return (
    <Modal visible={visible} transparent animationType="fade" onRequestClose={close}>
      <KeyboardAvoidingView behavior="padding" style={styles.dim}>
        <View accessibilityViewIsModal style={styles.form}>
          <Heading title="미터 금액을 입력해 주세요" subtitle={`${who} 하차`} />
          <MeterField text={text} onChange={setText} last={last} disabled={busy} autoFocus />
          {error ? <Failure>{error}</Failure> : null}
          <Pair left={<Button kind="outline" title="닫기" disabled={busy} onPress={close} />}>
            <Button title="하차 확인" busy={busy} disabled={!!problem} onPress={() => onSend(Number(text))} />
          </Pair>
        </View>
      </KeyboardAvoidingView>
    </Modal>
  );
}

export function FinishScreen({ trip, busy, error, onLeave, onComplete }: Common & { onComplete: () => void }) {
  const count = headcount(trip, people(trip));
  const stops = dropoffs(trip);
  const started = Date.parse(trip.started_at ?? '');
  const ended = lastAlightedAt(trip);
  const minutes = ended === null || Number.isNaN(started) ? UNKNOWN : `${Math.round((ended - started) / 60_000)}`;
  const last = stops[stops.length - 1]?.name;
  return (
    <Page title="운행 종료" onLeave={onLeave} error={error} footer={<Button title="운행 종료" busy={busy} onPress={onComplete} />}>
      <Hero title="모든 승객이 내렸어요" sub="실제 운행" value={minutes} unit="분" label={`실제 운행 ${minutes}분`} />
      <View style={styles.part}>
        <Stops
          items={[
            { key: 'pickup', time: at(trip.started_at), title: pickupName(trip), right: <Text style={styles.side}>출발지</Text> },
            ...alightings(trip).map((one, i) => ({
              key: `${i}`, time: at(one.at), title: one.stop.name, right: <Text style={styles.side}>{names(one.members)}{one.stop.name === last ? ' · 최종 하차지' : ' 하차'}</Text>,
            })),
          ]}
        />
      </View>
      <Rows items={[['하차 완료', `${count} / ${count}명`, 'checked'], ['일행', `${parties(trip).length}팀`, 'people'], ['마지막 하차 시각', ended === null ? UNKNOWN : clock(ended), 'clock']]} />
      <Note title="운행을 마치면 요금을 정산해요." />
    </Page>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: color.white },
  fill: { flex: 1, minWidth: 0 },
  body: { paddingHorizontal: 20, paddingTop: 16, paddingBottom: 16, gap: 18 },
  footer: { paddingHorizontal: 16, paddingVertical: 10, gap: 10 },
  problem: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  notice: { fontSize: size.text, fontWeight: '600', color: color.sub },
  goal: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'flex-start', columnGap: 12 },
  place: { flexGrow: 1, flexShrink: 1, flexBasis: 130 },
  far: { marginLeft: 'auto', alignItems: 'flex-end' },
  links: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'space-evenly' },
  link: { minHeight: 44, paddingHorizontal: 8, justifyContent: 'center' },
  linkText: { fontSize: size.text, fontWeight: '700', color: color.sub },
  part: { paddingTop: 18, gap: 12, borderTopWidth: 1, borderTopColor: color.line },
  section: { fontSize: size.lead, fontWeight: '800', color: color.ink },
  side: { flexShrink: 1, maxWidth: '45%', fontSize: size.text, textAlign: 'right', color: color.sub },
  party: { paddingTop: 14, gap: 12, borderTopWidth: 1, borderTopColor: color.line },
  partyRow: { minHeight: 44, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  partyName: { fontSize: size.body, fontWeight: '800', color: color.ink },
  partyCount: { fontWeight: '500', color: color.sub },
  open: { overflow: 'hidden', paddingHorizontal: 16, paddingVertical: 11, borderRadius: 13, fontSize: size.body, fontWeight: '800', color: color.white, backgroundColor: color.primary },
  waiting: { minHeight: 62, borderRadius: 16, alignItems: 'center', justifyContent: 'center', backgroundColor: color.line },
  waitingText: { fontSize: size.title, fontWeight: '800', color: color.sub },
  dim: { flex: 1, justifyContent: 'center', padding: 20, backgroundColor: color.dim },
  form: { padding: 20, gap: 18, borderRadius: 20, backgroundColor: color.white },
});
