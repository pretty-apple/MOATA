import { Button, color, Failure } from '@moata/shared';
import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { Image, KeyboardAvoidingView, Modal, Pressable, ScrollView, StyleSheet, Text, View, type ImageSourcePropType } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { carAt, distanceText, hasArrived, legEnd, nextManeuver, type Position } from '../navigation/guide';
import { Banner, GuideMap } from '../navigation/guide-map';
import { SHEET_OVERLAP, type MapStop } from '../navigation/map-props';
import { clock, Details, Done, Handle, Heading, OffText, OutlineButton, Row, Sheet, Stats, StopCard, TabBar, Tip, TopBar } from '../navigation/parts';
import { exitsOf } from './early';
import { EarlyForm } from './early-form';
import { routeLine, secondsTo } from './guidance';
import { MeterField } from './inputs';
import { alightings, canArrive, closedMeter, dropoffs, headcount, isBoarded, lastAlightedAt, meterProblem, names, parties, people, type Party, type Passenger, type Stop, type Trip } from './rules';
import type { useGuidance } from './use-guidance';

const GREEN = '#007d70';
const SOFT = '#526680';
const UNKNOWN = '-';
const PHONE = require('../../../assets/navigation/phone.png');

type Guided = { guidance: ReturnType<typeof useGuidance> };
type Common = { trip: Trip; busy: boolean; error: string; onLeave: () => void };

const at = (iso: string | null) => (iso ? clock(Date.parse(iso)) : UNKNOWN);
const pickupName = ({ pickup, entrance_name }: Trip) => (pickup ? `${pickup.name} ${pickup.bay_name}` : entrance_name ?? '승차 지점');

type Frame = { title: string; tool: ImageSourcePropType; toolLabel: string; onLeave: () => void; children: ReactNode; footer: ReactNode; error?: string };

export function Page({ title, tool, toolLabel, onLeave, children, footer, error = '' }: Frame) {
  return (
    <SafeAreaView style={styles.screen}>
      <TopBar title={title} tool={tool} toolLabel={toolLabel} onBack={onLeave} />
      <ScrollView style={styles.fill} contentContainerStyle={[styles.body, styles.page]}>{children}</ScrollView>
      {error ? <View style={styles.error}><Failure>{error}</Failure></View> : null}
      <View style={styles.footer}><View style={styles.fill}>{footer}</View></View>
      <TabBar />
    </SafeAreaView>
  );
}

function etaOf({ state }: Guided['guidance'], stopId: string) {
  const seconds = secondsTo(state, stopId);
  return seconds === null ? UNKNOWN : clock(Date.now() + seconds * 1000);
}

type MapPageProps = Guided & {
  title: string; tool: ImageSourcePropType; toolLabel: string; onLeave: () => void; pins: MapStop[]; place: string; onlyThisLeg: boolean;
  wide: boolean; onWide: (wide: boolean) => void; notice?: string; error: string; children: ReactNode; compact: ReactNode; footer: ReactNode;
};

function MapPage({ guidance, title, tool, toolLabel, onLeave, pins, place, onlyThisLeg, wide, onWide, notice, error, children, compact, footer }: MapPageProps) {
  const { state, position, guiding, gps, routeProblem } = guidance;
  const line = useMemo(() => (state ? routeLine(state, onlyThisLeg) : []), [state?.route, state?.guide.legIndex, onlyThisLeg]);
  const next = state && nextManeuver(state.route.maneuvers, state.guide.along, state.guide.legIndex);
  const arrived = isAtStop(guidance);
  const car = state ? carAt(state.route, state.guide.along, state.position) : position && { ...position, heading: position.heading ?? 0 };
  const problem = gps.problem || notice || routeProblem;
  return (
    <SafeAreaView style={styles.screen}>
      <TopBar title={title} tool={tool} toolLabel={toolLabel} onBack={onLeave} />
      <GuideMap wide={wide} line={line} stops={pins} car={car} follow={guiding && wide} moveMs={1000}>
        {guiding && next && (wide || !arrived) ? <Banner next={next} searching={state.searching} arrivedAt={arrived ? place : null} /> : null}
      </GuideMap>
      <Sheet>
        {guiding ? <Handle open={!wide} onPress={() => onWide(!wide)} /> : <View style={styles.gap} />}
        {problem ? (
          <View style={styles.problem}>
            <View style={styles.fill}>{gps.problem ? <Failure>{problem}</Failure> : <Text accessibilityLiveRegion="polite" style={styles.notice}>{problem}</Text>}</View>
            {gps.problem ? <Button small kind="soft" title="다시 시도" onPress={gps.retry} /> : null}
          </View>
        ) : null}
        {error ? <View style={styles.error}><Failure>{error}</Failure></View> : null}
        {wide ? <View style={styles.compact}>{compact}</View> : null}
      </Sheet>
      {wide ? null : (
        <>
          <ScrollView style={styles.fill} contentContainerStyle={styles.body}>{children}</ScrollView>
          <View style={styles.footer}>{footer}</View>
        </>
      )}
      <TabBar />
    </SafeAreaView>
  );
}

const isAtStop = ({ state }: Guided['guidance']) => state !== null && hasArrived(state.route.maneuvers, state.guide.along, state.guide.legIndex);

function ViaRow({ via }: { via: Trip['via'] }) {
  return via ? <Row icon={require('../../../assets/navigation/route.png')} title={via.name} detail={via.is_passed ? '이미 들렀어요' : '하차지로 가기 전에 들러요'} right="경유지" /> : null;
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

function leftOf({ state }: Guided['guidance']) {
  return state ? distanceText(Math.max(0, legEnd(state.route.maneuvers, state.guide.legIndex) - state.guide.along)) : UNKNOWN;
}

export function ArriveScreen({ trip, busy, error, onLeave, guidance, onArrive }: Common & Guided & { onArrive: (position: Position) => void }) {
  const [wide, setWide] = useState(guidance.guiding);
  const place = pickupName(trip);
  const pickup = trip.stops.find((s) => s.kind === 'PICKUP');
  const { position } = guidance;
  const ready = canArrive(position, Date.now());
  const groups = parties(trip);
  const count = headcount(trip, people(trip));
  const eta = pickup ? etaOf(guidance, pickup.stop_id) : UNKNOWN;
  const pins = useMemo(() => (pickup ? [{ lat: pickup.lat, lng: pickup.lng, name: place, active: true }] : []), [pickup?.lat, pickup?.lng, place]);
  const arriveButton = (
    <OutlineButton title={busy ? '도착 확인 중' : '승차장 도착'} disabled={!ready || busy} onPress={() => canArrive(position, Date.now()) && onArrive(position)} />
  );
  return (
    <MapPage
      guidance={guidance} title="승차장으로 이동" tool={PHONE} toolLabel="전화" onLeave={onLeave} place={place} onlyThisLeg pins={pins}
      wide={wide} onWide={setWide} notice={ready ? undefined : 'GPS 신호를 찾는 중'} error={error}
      compact={(
        <>
          <Stats items={[['목적지', trip.pickup?.bay_name ?? place], ['도착 예정', eta], ['남은 거리', leftOf(guidance)]]} />
          <View style={styles.actions}>{arriveButton}</View>
        </>
      )}
      footer={(
        <>
          <View style={styles.third}><Button kind="soft" title="상세 보기" disabled onPress={() => {}} /></View>
          <View style={styles.fill}>
            <Button
              title={guidance.guiding ? '길 안내 보기' : '길 안내 시작'} disabled={!guidance.state}
              onPress={() => {
                if (!guidance.guiding) guidance.begin();
                setWide(true);
              }}
            />
          </View>
        </>
      )}>
      <Heading title={place} subtitle={`${trip.entrance_name ? `${trip.entrance_name} · ` : ''}승객 ${count}명`} badge="배차 확정" />
      <Stats items={[['도착 예정', eta], ['승차 시각', at(trip.pickup_at)], ['남은 거리', leftOf(guidance)]]} />
      <Row
        icon={require('../../../assets/navigation/users.png')} title={`일행 ${groups.length}팀`} strong right={`총 ${count}명`}
        detail={groups.map(({ order, members }) => `일행 ${order}(${headcount(trip, members)}명)`).join(' · ')}
      />
      <Tip icon={require('../../../assets/navigation/note-pin.png')} title="지정된 칸에서 승객을 만나세요.">승차 지점이 바뀌면 다시 안내해 드려요.</Tip>
      <View style={styles.actions}>
        {arriveButton}
        <OffText title="배차 취소" />
      </View>
    </MapPage>
  );
}

const STATES: Record<Passenger['status'], { text: string; color: string; back: string }> = {
  WAITING: { text: '이동 중', color: SOFT, back: '#f3f6fa' },
  CHECKED_IN: { text: '체크인', color: '#225cf1', back: '#eaf1ff' },
  PIN_VERIFIED: { text: 'PIN 확인', color: '#225cf1', back: '#eaf1ff' },
  RECHECK: { text: '다시 확인', color: color.bad, back: '#fdeef0' },
  BOARDED: { text: '탑승 완료', color: GREEN, back: '#e5f7f1' },
  ALIGHTED: { text: '하차 완료', color: SOFT, back: '#f3f6fa' },
};

export function BoardScreen({ trip, error, onLeave, onOpen }: Common & { onOpen: (party: Party) => void }) {
  const all = people(trip);
  const total = headcount(trip, all);
  const boarded = headcount(trip, all.filter(isBoarded));
  const stops = dropoffs(trip);
  const goingTo = (p: Passenger) => stops.find((s) => s.passengers.some((one) => one.participant_id === p.participant_id))?.name ?? UNKNOWN;
  return (
    <Page title="탑승 확인" tool={PHONE} toolLabel="전화" onLeave={onLeave} error={error} footer={<View style={styles.waiting}><Text style={styles.waitingText}>승객 확인 중</Text></View>}>
      <Heading title="한 명씩 확인해 주세요" subtitle={`${pickupName(trip)} · ${at(trip.pickup_at)} 출발 예정`} />
      <View accessible accessibilityLabel={`탑승 완료 ${total}명 중 ${boarded}명`} style={styles.progress}>
        <View style={styles.progressRow}>
          <Text style={styles.progressTitle}>탑승 완료</Text>
          <Text style={styles.progressCount}>{boarded} / {total}명</Text>
        </View>
        <View style={styles.track}><View style={[styles.bar, { width: `${(boarded / total) * 100}%` }]} /></View>
      </View>
      {parties(trip).map((party) => (
        <Pressable
          key={party.callId} onPress={() => onOpen(party)} accessibilityRole="button" accessibilityLabel={`일행 ${party.order} ${headcount(trip, party.members)}명 탑승 확인`}
          style={({ pressed }) => (pressed ? { opacity: 0.7 } : null)}>
          <View style={styles.partyRow}>
            <Text style={styles.party}>일행 {party.order} · {headcount(trip, party.members)}명</Text>
            <Text style={styles.open}>{party.members.every(isBoarded) ? '확인 완료' : '탑승 확인'} ›</Text>
          </View>
          {party.members.map((p) => (
            <View key={p.participant_id} style={styles.person}>
              <Image source={p.status === 'WAITING' ? require('../../../assets/navigation/user-off.png') : require('../../../assets/navigation/user-on.png')} style={styles.face} />
              <View style={styles.personText}>
                <View style={styles.fill}>
                  <Text style={styles.name}>{p.display_name}</Text>
                  <Text style={styles.place}>{goingTo(p)}</Text>
                </View>
                <Text style={[styles.state, { color: STATES[p.status].color, backgroundColor: STATES[p.status].back }]}>{STATES[p.status].text}</Text>
              </View>
            </View>
          ))}
        </Pressable>
      ))}
      <Tip icon={require('../../../assets/navigation/info.png')} title="체크인은 승차장 도착을 뜻해요.">차에 오른 승객만 탑승을 확인해 주세요.</Tip>
    </Page>
  );
}

export function EmptyScreen({ trip, onLeave }: Common) {
  return (
    <Page title="탑승 확인" tool={PHONE} toolLabel="전화" onLeave={onLeave} footer={<Button title="운행 시작" disabled onPress={() => {}} />}>
      <Heading title="탑승한 승객이 없어요" subtitle="배차 취소를 기다리고 있어요" />
      <Details items={[['승차 지점', pickupName(trip)]]} />
    </Page>
  );
}

export function DepartScreen({ trip, busy, error, onLeave, guidance, onStart }: Common & Guided & { onStart: () => void }) {
  const count = headcount(trip, people(trip));
  const stops = dropoffs(trip);
  const seconds = secondsTo(guidance.state, stops.at(-1)?.stop_id);
  return (
    <Page
      title="출발 확인" tool={require('../../../assets/navigation/path.png')} toolLabel="경로" onLeave={onLeave} error={error}
      footer={<Button title="운행 시작" busy={busy} onPress={onStart} />}>
      <Heading title="모두 탑승했어요" subtitle={pickupName(trip)} />
      <Stats items={[['탑승', `${count} / ${count}명`], ['하차 지점', `${stops.length}곳`], ['예상 시간', seconds === null ? UNKNOWN : `${Math.max(1, Math.round(seconds / 60))}분`]]} />
      <ViaRow via={trip.via} />
      <Text accessibilityRole="header" style={styles.section}>하차 순서</Text>
      <View>
        {stops.length > 1 ? <View style={styles.orderLine} /> : null}
        {stops.map((stop, i) => (
          <View key={stop.stop_id} style={styles.order}>
            <View style={[styles.number, i ? null : styles.firstNumber]}><Text style={[styles.numberText, i ? null : { color: '#ffffff' }]}>{i + 1}</Text></View>
            <View style={styles.orderText}>
              <Text style={[styles.orderName, i ? null : { color: GREEN }]}>{stop.name}</Text>
              <Text style={styles.orderPeople}>{names(stop.passengers)}</Text>
              <Text style={[styles.orderAt, i ? null : { color: GREEN }]}>{etaOf(guidance, stop.stop_id)} 예정</Text>
            </View>
          </View>
        ))}
      </View>
      <Tip icon={require('../../../assets/navigation/check-small.png')} title="출발하면 탑승 명단이 확정돼요.">운행 중에도 조건이 맞으면 합류 요청이 와요.</Tip>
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
        guidance={guidance} title="운행 중" tool={require('../../../assets/navigation/headset.png')} toolLabel="고객센터" onLeave={onLeave}
        pins={pins} place={stop.name} onlyThisLeg={false} wide={wide} onWide={setWide} error={asking || early ? '' : error}
        compact={(
          <>
            <Stats items={[['목적지', stop.name], ['도착 예정', etaOf(guidance, stop.stop_id)], ['남은 거리', leftOf(guidance)]]} />
            <ViaCheck via={trip.via} busy={busy} onVia={onVia} />
            {button}
            {links}
          </>
        )}
        footer={<View style={styles.fill}>{button}{links}</View>}>
        <Heading title={arrived ? `${stop.name}에 도착했어요` : `${stop.name}으로 이동하고 있어요`} subtitle={`${who} 님이 내리면 하차를 확인하세요.`} />
        <StopCard passenger={who} code={`일행 ${party.order}`} name={stop.name} count={party.members.length} />
        <ViaCheck via={trip.via} busy={busy} onVia={onVia} />
        {later.length ? <Text accessibilityRole="header" style={styles.section}>다음 하차</Text> : null}
        {later.map((one, i) => (
          <Row
            key={`${one.stop.stop_id}/${one.order}`} icon={require('../../../assets/navigation/route.png')} title={one.stop.name} strong={i === 0}
            detail={`일행 ${one.order} · ${names(one.members)}`} right={one.stop === stop ? '같은 곳' : `${etaOf(guidance, one.stop.stop_id)} 예정`}
          />
        ))}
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
          <View style={styles.actions}>
            <View style={styles.third}><Button kind="soft" title="닫기" disabled={busy} onPress={close} /></View>
            <View style={styles.fill}><Button title="하차 확인" busy={busy} disabled={!!problem} onPress={() => onSend(Number(text))} /></View>
          </View>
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
  const items = alightings(trip).map((one) => ({ name: one.stop.name, passenger: names(one.members), at: at(one.at) }));
  return (
    <Page
      title="운행 종료" tool={require('../../../assets/navigation/receipt.png')} toolLabel="운행 내역" onLeave={onLeave} error={error}
      footer={<Button title="운행 종료" busy={busy} onPress={onComplete} />}>
      <Heading title="모든 승객이 내렸어요" subtitle={`${at(trip.started_at)} 출발`} />
      <Stats
        items={[
          ['실제 운행', ended === null || Number.isNaN(started) ? UNKNOWN : `${Math.round((ended - started) / 60_000)}분`],
          ['하차 완료', `${count} / ${count}명`], ['일행', `${parties(trip).length}팀`],
        ]}
      />
      <Done items={items} />
      <Details items={[['출발지', pickupName(trip)], ['최종 하차지', stops[stops.length - 1]?.name ?? UNKNOWN], ['마지막 하차 시각', ended === null ? UNKNOWN : clock(ended)]]} />
      <Tip icon={require('../../../assets/navigation/info.png')} title="운행을 마치면 요금을 정산해요." />
    </Page>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: '#ffffff' },
  fill: { flex: 1 },
  third: { flex: 0.48 },
  gap: { height: SHEET_OVERLAP },
  body: { paddingHorizontal: 21, paddingTop: 4, paddingBottom: 12, gap: 13 },
  page: { paddingTop: 16 },
  compact: { paddingHorizontal: 20, paddingBottom: 12, gap: 12 },
  problem: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 20, paddingBottom: 12 },
  notice: { fontSize: 14, fontWeight: '600', color: SOFT },
  error: { paddingHorizontal: 21, paddingBottom: 10 },
  footer: { flexDirection: 'row', gap: 11, paddingHorizontal: 21, paddingVertical: 10 },
  actions: { flexDirection: 'row', gap: 12 },
  links: { flexDirection: 'row', justifyContent: 'space-evenly' },
  link: { minHeight: 44, paddingHorizontal: 8, justifyContent: 'center' },
  linkText: { fontSize: 14, fontWeight: '700', color: SOFT },
  section: { fontSize: 19, fontWeight: '800', color: color.ink },
  progress: { padding: 17, gap: 14, borderRadius: 16, backgroundColor: '#e5f7f1' },
  progressRow: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  progressTitle: { fontSize: 16, fontWeight: '700', color: color.ink },
  progressCount: { fontSize: 20, fontWeight: '800', color: GREEN },
  track: { height: 6, borderRadius: 3, backgroundColor: '#c3e5db' },
  bar: { height: 6, borderRadius: 3, backgroundColor: GREEN },
  partyRow: { minHeight: 44, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  party: { fontSize: 18, fontWeight: '800', color: SOFT },
  open: { fontSize: 15, fontWeight: '700', color: GREEN },
  person: { minHeight: 68, flexDirection: 'row', alignItems: 'center', gap: 13 },
  face: { width: 43, height: 43 },
  personText: { flex: 1, minHeight: 68, flexDirection: 'row', alignItems: 'center', gap: 12, borderBottomWidth: 1, borderBottomColor: '#e4eaf2' },
  name: { fontSize: 16, fontWeight: '700', color: color.ink },
  place: { marginTop: 5, fontSize: 14, fontWeight: '500', color: SOFT },
  state: { overflow: 'hidden', minWidth: 84, paddingVertical: 6, paddingHorizontal: 12, borderRadius: 15, fontSize: 13, fontWeight: '700', textAlign: 'center' },
  waiting: { minHeight: 50, borderRadius: 12, alignItems: 'center', justifyContent: 'center', backgroundColor: '#9baabd' },
  waitingText: { fontSize: 16, fontWeight: '700', color: '#ffffff' },
  orderLine: { position: 'absolute', left: 17, top: 34, bottom: 34, width: 2, backgroundColor: '#d8e2f0' },
  order: { minHeight: 68, flexDirection: 'row', alignItems: 'center', gap: 15 },
  number: { marginLeft: 2, width: 32, height: 32, borderRadius: 16, alignItems: 'center', justifyContent: 'center', backgroundColor: '#e5f7f1' },
  firstNumber: { backgroundColor: GREEN },
  numberText: { fontSize: 14, fontWeight: '800', color: GREEN },
  orderText: { flex: 1, minHeight: 68, flexDirection: 'row', alignItems: 'center', gap: 8, borderBottomWidth: 1, borderBottomColor: '#e4eaf2' },
  orderName: { flex: 1.1, fontSize: 16, fontWeight: '700', color: color.ink },
  orderPeople: { flex: 0.8, fontSize: 14, fontWeight: '600', color: SOFT },
  orderAt: { flex: 1, fontSize: 14, fontWeight: '700', color: color.ink, textAlign: 'right' },
  dim: { flex: 1, justifyContent: 'center', padding: 21, backgroundColor: '#12244099' },
  form: { padding: 21, gap: 18, borderRadius: 20, backgroundColor: '#ffffff' },
});
