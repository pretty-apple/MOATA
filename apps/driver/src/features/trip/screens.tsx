import { Badge, Button, Check, color, Done, Failure, gradient, Hero, LinkRow, Note, Pair, Person, Rows, size, Stops, Text, useSecondsLeft } from '@moata/shared';
import { useEffect, useMemo, useRef, useState, type ComponentProps, type ReactNode } from 'react';
import { KeyboardAvoidingView, Platform, Pressable, ScrollView, StyleSheet, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { api } from '../auth/api';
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
import { alightings, askedParty, canArrive, dropoffs, hasStayed, headcount, isBoarded, isLate, lastAlightedAt, meterProblem, names, parties, people, stayNear, waiting, whoAsked, type Party, type Passenger, type Stay, type Stop, type Trip } from './rules';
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
  summary?: ReactNode; compact?: boolean; notice?: string; error: string; children?: ReactNode; footer: ReactNode;
};

export function MapPage({ guidance, onLeave, pins, place, onlyThisLeg, summary, compact, notice, error, children, footer }: MapPageProps) {
  const { state, position, guiding, gps, routeProblem } = guidance;
  const line = useMemo(() => (state ? routeLine(state, onlyThisLeg) : []), [state?.route, state?.guide.legIndex, state?.guide.along, onlyThisLeg]);
  // 길이 줄어들 때마다 지도가 다시 맞춰지지 않게, 한눈에 볼 범위는 처음 길로 정한다
  const focus = useMemo(() => [...line, ...pins], [state?.route, state?.guide.legIndex, onlyThisLeg, pins]);
  const next = state && nextManeuver(state.route.maneuvers, state.guide.along, state.guide.legIndex);
  const arrived = isAtStop(guidance);
  const car = state ? carAt(state.route, state.guide.along, state.position) : position && { ...position, heading: position.heading ?? 0 };
  const problem = gps.problem || notice || routeProblem;
  return (
    <SafeAreaView edges={['bottom']} style={styles.screen}>
      <GuideMap line={line} stops={pins} car={car} focus={focus.length ? focus : undefined} follow={guiding} moveMs={1000} onBack={onLeave}>
        {guiding && next ? <Banner next={next} searching={state.searching} arrivedAt={arrived ? place : null} /> : null}
      </GuideMap>
      <Sheet
        summary={summary} compact={compact}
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

export function ArriveScreen({ trip, active, busy, error, onLeave, guidance, onArrive }: Common & Guided & { active: boolean; onArrive: (position: Position | null) => void }) {
  const { guiding } = guidance;
  const place = pickupName(trip);
  const pickup = trip.stops.find((s) => s.kind === 'PICKUP');
  const { position } = guidance;
  const ready = canArrive(position, Date.now());
  const [asking, setAsking] = useState(false);
  const [isSent, setSent] = useState(false); // 창을 열기 전의 오류는 창에 보이지 않는다
  const stay = useRef<Stay>(null);
  const arrived = useRef(false);
  useEffect(() => {
    stay.current = active ? stayNear(stay.current, trip, position, Date.now()) : null;
    if (!stay.current) arrived.current = false;
    if (arrived.current || busy || !position || !hasStayed(stay.current, position)) return;
    arrived.current = true; // 실패하면 '승차장 도착' 버튼으로 직접 누른다
    onArrive(position);
  }, [active, position, busy]);
  const groups = parties(trip);
  const count = headcount(trip, people(trip));
  const eta = pickup ? etaOf(guidance, pickup.stop_id) : UNKNOWN;
  const pins = useMemo(() => (pickup ? [{ lat: pickup.lat, lng: pickup.lng, name: place, active: true }] : []), [pickup?.lat, pickup?.lng, place]);
  const ask = () => {
    setSent(false);
    setAsking(true);
  };
  const confirm = () => {
    setSent(true);
    onArrive(canArrive(position, Date.now()) ? position : null);
  };
  const arriveButton = (kind: 'primary' | 'outline') => (
    <Button kind={kind} title={busy ? '도착 확인 중' : '승차장 도착'} disabled={busy} onPress={() => (canArrive(position, Date.now()) ? onArrive(position) : ask())} />
  );
  const closeAsk = () => {
    if (!busy) setAsking(false);
  };
  return (
    <>
      <MapPage
        guidance={guidance} onLeave={onLeave} place={place} onlyThisLeg pins={pins}
        notice={ready ? undefined : 'GPS 신호를 찾는 중'} error={asking ? '' : error} compact={guiding}
        footer={guiding ? arriveButton('primary') : <Pair even left={arriveButton('outline')}><Button title="길 안내 시작" disabled={!guidance.state} onPress={guidance.begin} /></Pair>}
        summary={guiding ? <Stats items={[['목적지', trip.pickup?.bay_name ?? place], ['도착 예정', eta], ['남은 거리', leftOf(guidance)]]} /> : (
          <>
            <View style={styles.goal}>
              <View style={styles.place}><Heading label="승차장으로 이동" title={place} subtitle={trip.entrance_name ? `${trip.entrance_name}\n남은 거리` : '남은 거리'} /></View>
              <View style={styles.far}><View><Badge text="배차 확정" /></View>{guidance.state ? <Distance text={leftOf(guidance)} /> : <Text style={styles.side}>찾는 중</Text>}</View>
            </View>
            <Stats items={[['승차 시각', at(trip.pickup_at)], ['도착 예정', eta]]} />
          </>
        )}>
        {guiding ? <Rows items={[['승차장', place, 'pin'], ['승차 시각', at(trip.pickup_at), 'clock']]} /> : null}
        <LinkRow
          icon="people" title={`일행 ${groups.length}팀`} right={`총 ${count}명`}
          sub={groups.map(({ order, members }) => `일행 ${order}(${headcount(trip, members)}명)`).join(' · ')}
        />
      </MapPage>
      <Popup visible={active && asking} onClose={closeAsk}>
        <Heading label="직접 도착 확인" title="승차장에 도착했나요?" subtitle="GPS로 위치를 확인하지 못했어요. 승차장이 맞는지 직접 보고 눌러 주세요." />
        <Rows items={[['승차장', place, 'pin'], ['승차 시각', at(trip.pickup_at), 'clock']]} />
        <Failure>{isSent ? error : ''}</Failure>
        <Pair left={<Button kind="outline" title="아니요" disabled={busy} onPress={closeAsk} />}>
          <Button title="네, 도착했어요" busy={busy} onPress={confirm} />
        </Pair>
      </Popup>
    </>
  );
}

const STATES: Record<Passenger['status'], ComponentProps<typeof Badge>> = {
  WAITING: { text: '이동 중', tone: 'plain' },
  CHECKED_IN: { text: '체크인' },
  PIN_VERIFIED: { text: '확인됨' },
  RECHECK: { text: '다시 확인', tone: 'bad' },
  BOARDED: { text: '탑승 완료' },
  ALIGHTED: { text: '하차 완료', tone: 'plain' },
};

type BoardProps = Common & { active: boolean; onOpen: (party: Party) => void; onBoard: (party: Party) => void; onAbsent: (party: Party, isContacted: boolean) => void };

export function BoardScreen({ trip, active, busy, error, onLeave, onOpen, onBoard, onAbsent }: BoardProps) {
  const [chosen, setChosen] = useState<string | null>(null);
  const [absent, setAbsent] = useState<string[]>([]);
  const left = useSecondsLeft(api.clock, trip.boarding_deadline_at);
  const late = isLate(trip, api.clock.now());
  const asked = askedParty(trip, { chosen, absent }, late);
  const wait = left ? `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}` : null;
  const later = (party: Party) => {
    setChosen(null);
    setAbsent((old) => [...old, party.callId, ...(late ? [`${party.callId}/late`] : [])]);
  };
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
        const isAbsent = !isDone && absent.includes(party.callId);
        return (
          <View key={party.callId} style={styles.party}>
            <View style={styles.partyRow}>
              <Text style={styles.partyName}>일행 {party.order} <Text style={styles.partyCount}>{headcount(trip, party.members)}명</Text></Text>
              {isDone ? <Done text="확인 완료" /> : (
                <Pressable
                  onPress={() => setChosen(party.callId)} accessibilityRole="button" accessibilityLabel={`일행 ${party.order} ${headcount(trip, party.members)}명 탑승 확인`}
                  style={({ pressed }) => [styles.open, pressed ? { opacity: 0.7 } : null]}>
                  <Text style={styles.openText}>탑승 확인</Text>
                </Pressable>
              )}
            </View>
            {isAbsent ? <Text accessibilityLiveRegion="polite" style={styles.notice}>{late ? '승차 마감이 지났어요' : `아직 안 탔어요${wait ? ` · 마감까지 ${wait}` : ''}`}</Text> : null}
            {party.members.map((p) => (
              <Person key={p.participant_id} mark={[...p.display_name][0]} title={p.display_name} sub={goingTo(p)} isMe={p.status === 'CHECKED_IN' || p.status === 'PIN_VERIFIED'} right={<Badge {...STATES[p.status]} />} />
            ))}
            {isDone ? null : <LinkText title="승객별로 확인하거나 연락하기" disabled={busy} onPress={() => onOpen(party)} />}
          </View>
        );
      })}
      <Note title="체크인은 승차장 도착을 뜻해요." />
      {asked ? (
        <AskBoarding
          key={`${asked.callId}/${late}`} trip={trip} party={asked} visible={active} late={late} wait={wait} busy={busy} error={error}
          onBoard={() => onBoard(asked)} onLater={() => later(asked)} onAbsent={(isContacted) => onAbsent(asked, isContacted)}
        />
      ) : null}
    </Page>
  );
}

type AskProps = {
  trip: Trip; party: Party; visible: boolean; late: boolean; wait: string | null; busy: boolean; error: string;
  onBoard: () => void; onLater: () => void; onAbsent: (isContacted: boolean) => void;
};

/** GPS는 이 창을 띄우기만 한다. 탔는지는 기사가 눌러 정한다. */
function AskBoarding({ trip, party, visible, late, wait, busy, error, onBoard, onLater, onAbsent }: AskProps) {
  const [checking, setChecking] = useState(false);
  const [contacted, setContacted] = useState(false);
  const left = waiting(party);
  const who = whoAsked(trip, party);
  const close = () => {
    if (!busy) onLater();
  };
  return (
    <Popup visible={visible} onClose={close}>
      <Heading
        label={`일행 ${party.order} · ${headcount(trip, party.members)}명`} title={checking ? `${who} 타지 않았나요?` : `${who} 탑승하셨나요?`}
        subtitle={checking ? '노쇼로 처리하면 되돌릴 수 없어요.' : `${pickupName(trip)}에서 차에 오른 것을 직접 보고 눌러 주세요.`}
      />
      <Rows items={[['승객', names(left), 'people'], ['승차 시각', at(trip.pickup_at), 'clock']]} />
      {checking ? <Check label="승객에게 연락해 봤어요" checked={contacted} disabled={busy} onChange={setContacted} /> : null}
      <Failure>{error}</Failure>
      {checking ? (
        <Pair left={<Button kind="outline" title="돌아가기" disabled={busy} onPress={() => setChecking(false)} />}>
          <Button kind="danger" title="노쇼 처리" busy={busy} onPress={() => onAbsent(contacted)} />
        </Pair>
      ) : (
        <View style={styles.answers}>
          <Answer title="탑승 완료" busy={busy} onPress={onBoard} />
          <Answer outline title="미탑승" busy={busy} onPress={() => (late ? setChecking(true) : onLater())} />
        </View>
      )}
      {checking ? null : <Text style={styles.waitText}>{late ? '승차 마감이 지났어요. 미탑승을 누르면 노쇼로 처리할 수 있어요.' : `미탑승을 눌러도 ${wait ? `마감까지 ${wait} 동안 ` : ''}기다렸다가 다시 물어봐요.`}</Text>}
      {late && !checking ? <LinkText title="닫고 연락하기" disabled={busy} onPress={onLater} /> : null}
    </Popup>
  );
}

function Answer({ title, outline, busy, onPress }: { title: string; outline?: boolean; busy: boolean; onPress: () => void }) {
  return (
    <Pressable
      onPress={onPress} disabled={busy} accessibilityRole="button" accessibilityLabel={title} accessibilityState={{ busy, disabled: busy }}
      style={({ pressed }) => [styles.answer, outline ? styles.answerOutline : styles.answerMain, busy ? { opacity: 0.45 } : pressed ? { opacity: 0.8 } : null]}>
      <Text maxFontSizeMultiplier={1.2} style={[styles.answerText, outline ? { color: color.ink } : null]}>{title}</Text>
    </Pressable>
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

type DropProps = Common & Guided & { stop: Stop; party: Party; onAlight: (stop: Stop, party: Party) => void; onInterrupt: () => void; onVia: () => void };

export function DropScreen({ trip, stop, party, busy, error, onLeave, guidance, onAlight, onInterrupt, onVia }: DropProps) {
  const arrived = isAtStop(guidance);
  const turn = `${stop.stop_id}/${party.callId}`;
  const [askedTurn, setAskedTurn] = useState('');
  const [early, setEarly] = useState(false);
  const asking = askedTurn === turn; // 다음 일행이나 하차지로 넘어가면 저절로 닫힌다
  const closeAsk = () => {
    if (!busy) setAskedTurn('');
  };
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
  const button = <Button title={`${who} 님 하차 완료`} busy={busy} onPress={() => setAskedTurn(turn)} />;
  const links = (
    <View style={styles.links}>
      {exitsOf(trip).length ? <LinkText title="다른 승객이 먼저 내려요" disabled={busy} onPress={() => setEarly(true)} /> : null}
      <LinkText title="운행 중단" danger disabled={busy} onPress={onInterrupt} />
    </View>
  );
  return (
    <>
      <MapPage
        guidance={guidance} onLeave={onLeave} pins={pins} place={stop.name} onlyThisLeg={false} compact={!arrived} error={early || asking ? '' : error}
        footer={<>{button}{links}</>}
        summary={<Stats items={[['목적지', stop.name], ['도착 예정', etaOf(guidance, stop.stop_id)], ['남은 거리', leftOf(guidance)]]} />}>
        <ViaCheck via={trip.via} busy={busy} onVia={onVia} />
        <Heading label="운행 중" title={arrived ? `${stop.name}에 도착했어요` : `${stop.name}으로 이동하고 있어요`} subtitle={`${who} 님이 내린 것을 보고 눌러 주세요.`} />
        <StopCard passenger={who} code={`일행 ${party.order}`} name={stop.name} count={party.members.length} order={stops.indexOf(stop) + 1} />
        {later.length ? <Text accessibilityRole="header" style={styles.section}>다음 하차</Text> : null}
        {later.length ? (
          <Stops
            items={later.map((one) => ({
              key: `${one.stop.stop_id}/${one.order}`, time: one.stop === stop ? '같은 곳' : etaOf(guidance, one.stop.stop_id), title: one.stop.name,
              right: <Text style={styles.side}>일행 {one.order} · {names(one.members)}</Text>,
            }))}
          />
        ) : null}
      </MapPage>
      <Popup visible={asking} onClose={closeAsk}>
        <Heading
          label={`일행 ${party.order} · ${headcount(trip, party.members)}명`} title={`${who} 님이 내렸나요?`}
          subtitle={arrived ? '확인하면 되돌릴 수 없어요.' : `아직 하차지에 도착하지 않았어요. 남은 거리 ${leftOf(guidance)}. 확인하면 되돌릴 수 없어요.`}
        />
        <Rows items={[['내리는 곳', stop.name, 'pin'], ['승객', who, 'people']]} />
        <Failure>{error}</Failure>
        <Pair left={<Button kind="outline" title="아니요" disabled={busy} onPress={closeAsk} />}>
          <Button title="네, 내렸어요" busy={busy} onPress={() => onAlight(stop, party)} />
        </Pair>
      </Popup>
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

export function FinishScreen({ trip, busy, error, onLeave, onComplete }: Common & { onComplete: (meter: number) => void }) {
  const [text, setText] = useState('');
  const problem = meterProblem(text, trip.meter_total_krw) || (Number(text) ? '' : '미터 금액을 확인해 주세요.');
  const count = headcount(trip, people(trip));
  const stops = dropoffs(trip);
  const started = Date.parse(trip.started_at ?? '');
  const ended = lastAlightedAt(trip);
  const minutes = ended === null || Number.isNaN(started) ? UNKNOWN : `${Math.round((ended - started) / 60_000)}`;
  const last = stops[stops.length - 1]?.name;
  return (
    <KeyboardAvoidingView behavior={Platform.OS === 'ios' ? 'padding' : undefined} style={styles.fill}>
      <Page title="운행 종료" onLeave={onLeave} error={error} footer={<Button title="운행 종료" busy={busy} disabled={!!problem} onPress={() => onComplete(Number(text))} />}>
        <Hero title="모든 승객이 내렸어요" sub="실제 운행" value={minutes} unit="분" label={`실제 운행 ${minutes}분`} />
        <MeterField text={text} onChange={setText} last={trip.meter_total_krw} disabled={busy} />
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
        <Note title="운행을 마치면 일행마다 탄 거리만큼 나눠 정산해요." />
      </Page>
    </KeyboardAvoidingView>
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
  open: { paddingHorizontal: 16, paddingVertical: 11, borderRadius: 13, backgroundColor: color.primary, backgroundImage: gradient },
  openText: { fontSize: size.body, fontWeight: '800', color: color.white },
  waiting: { minHeight: 62, borderRadius: 16, alignItems: 'center', justifyContent: 'center', backgroundColor: color.line },
  waitingText: { fontSize: size.title, fontWeight: '800', color: color.sub },
  answers: { gap: 10 },
  answer: { minHeight: 76, borderRadius: 18, alignItems: 'center', justifyContent: 'center' },
  answerMain: { backgroundColor: color.primary, backgroundImage: gradient },
  answerOutline: { borderWidth: 1, borderColor: color.border, backgroundColor: color.white },
  answerText: { fontSize: size.title, fontWeight: '800', color: color.white },
  waitText: { textAlign: 'center', fontSize: size.text, color: color.sub },
});
