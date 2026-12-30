import { Amount, ApiError, Button, Check, color, Failure, Heading, Note, Rows, Screen, size, Text, useTask } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { api, useSession } from '../../features/auth/api';
import { MainBar } from '../../features/entry/main-bar';
import { createPartyApi, timeText } from '../../features/party/api';
import { LoadFailure } from '../../features/pool/controls';
import { useLive } from '../../features/pool/session';
import { createCall, getPoolEstimate, inSession, listCards, listZoneEstimates, rideFlow, type Card, type PoolEstimate } from '../../features/ride-request/api';
import { createVisit, isNotResent, newTicket, recover, resend, sendTicket } from '../../features/ride-request/call';
import {
  dropReview, forget, pendingOf, readConfirm, readPartyConditions, readPartyPlan, readyNote, reviewOf, watchFlows,
  type PartyBlock, type PartyCheck, type Review, type RideFlow,
} from '../../features/ride-request/conditions';
import { minuteRange, minutes, won } from '../../features/ride-request/format';
import { matchingHref, PATHS, readIsSolo, readRideConditions, readRidePlan } from '../../features/ride-request/handoff';
import { openOnly, PartyStop, RestartRide } from '../../features/ride-request/restart';
import { SoloConfirm } from '../../features/ride-request/solo-confirm';

/** P07 신청 전 지연 안내. 일행끼리 타기는 P06에서 모두가 확인한 경로로만 열리고, 혼자 타기는 P03에서 바로 온다. 주소를 직접 열면 처음부터 다시 고른다. */
export default function Confirm() {
  const params = useLocalSearchParams();
  const { tokens, session } = useSession();
  return tokens ? <Opened key={JSON.stringify([session, params])} session={session} params={params} /> : null;
}

function Opened({ session, params }: { session: number; params: Parameters<typeof readPartyPlan>[0] }) {
  const [flow] = useState(() => rideFlow(session));
  useSyncExternalStore(watchFlows, () => flow.sent);
  // 결과를 모르는 신청이 있으면 주소와 상관없이 그 신청부터 확인한다. 그 신청을 버렸고 그사이 P06에서 새로 확인한 경로가 있으면 그것으로 넘어간다
  const found = pendingOf(flow) ?? reviewOf(flow, readPartyPlan(params), readPartyConditions(params));
  const [shown, setShown] = useState(found);
  if (found && found !== shown) setShown(found);
  const review = found ?? shown;
  if (!review) {
    const plan = readIsSolo(params) ? readRidePlan(params) : null;
    const conditions = plan && readRideConditions(params);
    return plan && conditions ? <SoloConfirm session={session} plan={plan} conditions={conditions} /> : <RestartRide />;
  }
  return <ConfirmRide key={JSON.stringify([review.plan, review.conditions, review.checked])} session={session} flow={flow} review={review} />;
}

type Seen = { check: PartyCheck | null; cards: Card[] | null }; // null은 읽지 않은 것이다

const now = () => api.clock.past() ?? Date.now();

/** 다시 보내지 않은 이유는 flow.sent에 남는다. 이 화면의 오류로도 남기면 그다음에 읽은 상태를 가린다. */
const skipNotResent = (e: unknown) => {
  if (!isNotResent(e)) throw e;
};

function ConfirmRide({ session, flow, review }: { session: number; flow: RideFlow; review: Review }) {
  const { plan, conditions } = review;
  const { origin, destination, pickupZone } = plan;
  const router = useRouter();
  const [send] = useState(() => inSession(session));
  const [party] = useState(() => createPartyApi(api.inSession(session)));
  const sent = useSyncExternalStore(watchFlows, () => flow.sent); // 보낼 때는 이것이 아니라 flow를 본다
  const pending = pendingOf(flow);
  const [estimate, setEstimate] = useState<PoolEstimate | null>(null);
  const [walkSeconds, setWalkSeconds] = useState<number | null>(null);
  const [methodId, setMethodId] = useState(pending?.body.method_id ?? '');
  const estimating = useTask();
  const applying = useTask();
  const post = (body: Parameters<typeof createCall>[0], key: string, canResend: () => boolean) => createCall(body, key, send, canResend);
  const [visit] = useState(createVisit);
  useFocusEffect(useCallback(() => visit.enter(), []));

  const live = useLive(async (): Promise<Seen> => {
    if (flow.sent?.kind === 'UNKNOWN') {
      const check = await recover(party, flow, now);
      return { check: check?.kind === 'NONE' ? null : check, cards: null }; // 접수된 일행은 내 일행 조회에 없는 것이 정상이다
    }
    if (pendingOf(flow)) return { check: null, cards: null }; // 답을 기다린다
    const [check, cards] = await Promise.all([readConfirm(party, review), listCards(send)]);
    if (check.kind === 'ROUTE') dropReview(flow, review);
    return { check, cards };
  }, true);

  // 다른 화면이 보낸 신청이라도 결과가 바뀌면 다시 읽는다. 거절됐으면 일행과 카드를, 결과를 모르면 진행 중인 호출부터 읽는다
  const last = useRef(sent);
  useEffect(() => {
    const before = last.current;
    last.current = sent;
    if (before === sent || before?.kind === 'ACCEPTED' || sent?.kind === 'SENDING' || sent?.kind === 'ACCEPTED') return;
    void live.load();
  }, [sent]);
  // 접수됐으면 보고 있는 화면이 넘어간다. 떠나 있었으면 돌아왔을 때 넘어간다
  useFocusEffect(
    useCallback(() => {
      if (sent?.kind !== 'ACCEPTED' || flow.sent !== sent) return;
      forget(flow, sent);
      openOnly(router, matchingHref(sent.call));
    }, [sent]),
  );

  const loadEstimate = () => estimating.run(async () => setEstimate(await getPoolEstimate(plan, conditions.headcount, conditions.taxiType, send)));
  const loadWalk = async () => {
    const found = pickupZone && (await listZoneEstimates(origin, send).catch(() => null))?.items.find((one) => one.pickup_zone_id === pickupZone.pickupZoneId);
    setWalkSeconds(found ? found.walk_seconds : null);
  };
  useFocusEffect(
    useCallback(() => {
      void loadEstimate();
      void loadWalk();
    }, []),
  );

  const { check = null, cards = null } = live.seen?.value ?? {};
  const card = cards?.find((one) => one.method_id === methodId) ?? cards?.find((one) => one.is_default) ?? cards?.[0];

  // 누를 때 일행, 경로 버전, 카드를 다시 읽고, 보고 있던 그대로일 때만 새 신청을 만든다. 읽는 사이 떠났으면 돌아왔어도 보내지 않는다
  const apply = () => {
    const isHere = visit.press();
    return applying.run(async () => {
      await live.load();
      const fresh = live.current()?.value;
      if (!isHere() || pendingOf(flow) || !card || fresh?.check?.kind !== 'READY' || !fresh.cards) return;
      if (!fresh.cards.some((one) => one.method_id === card.method_id)) throw new ApiError(0, 'CARD_CHANGED', '고른 카드를 더는 쓸 수 없어요. 카드를 다시 골라 주세요.');
      await sendTicket(flow, newTicket(review, card.method_id, randomUUID(), now()), post, isHere).catch(skipNotResent);
    });
  };
  const sendAgain = () => {
    const isHere = visit.press();
    return applying.run(async () => {
      // null이면 보내지 않은 것이라 그 이유를 보여 준다. 갱신하다 멈췄으면 flow.sent가 바뀌어 저절로 다시 읽는다
      if ((await resend(party, flow, post, now, isHere).catch(skipNotResent)) === null) await live.load();
    });
  };

  const goBack = () => (router.canGoBack() ? router.back() : router.replace(PATHS.route));
  const isSending = applying.busy || sent?.kind === 'SENDING';
  // 거절은 그 신청이 확인한 경로에만 해당한다. P06에서 새로 확인하고 왔으면 막지 않는다
  const rejected = sent?.kind === 'REJECTED' && sent.ticket.checked === review.checked ? sent : null;
  const recovery = rejected?.recovery ?? null;
  const refused: PartyBlock | null = recovery === 'ROUTE' ? { kind: 'ROUTE' } : recovery === 'CONDITIONS' ? { kind: 'CHANGED' } : null;
  const block = check && check.kind !== 'READY' ? check : refused;
  const isUnknown = sent?.kind === 'UNKNOWN' && !isSending && !block;
  const expired = sent?.kind === 'EXPIRED' && sent.ticket.checked.groupId === review.checked.groupId ? sent.ticket : null;
  const failure = applying.error || rejected?.message || (sent?.kind === 'UNKNOWN' ? sent.message : '');
  const delay = estimate?.delay_notice;
  const option = estimate?.options.find((one) => one.mode === conditions.mode);
  const waiting = delay ? minuteRange(delay.wait_min_seconds, delay.wait_max_seconds) : option?.wait_seconds == null ? '확인 중' : `${minutes(option.wait_seconds)}분`;
  return (
    <Screen
      title={delay?.is_delayed ? '평소보다 오래 걸려요' : '신청 내용을 확인해 주세요'} subtitle={(delay?.is_delayed && delay.reason) || undefined} onBack={goBack} bar={<MainBar active="택시 호출" />}
      footer={
        <>
          <Failure>{failure}</Failure>
          {recovery === 'CARD' || recovery === 'UNPAID' ? (
            <Button kind="soft" title={recovery === 'CARD' ? '내 카드 확인하기' : '미결제 요금 확인하기'} onPress={() => router.push('/me/pay')} />
          ) : null}
          {block ? (
            <PartyStop block={block} plan={plan} conditions={conditions} />
          ) : isUnknown ? (
            <>
              <Note title="보낸 신청의 결과를 확인하지 못했어요">
                {`${live.isReady ? '진행 중인 호출은 아직 보이지 않아요. ' : ''}이미 접수됐을 수 있어 새로 신청할 수 없어요. 같은 신청을 다시 보내면 두 번 접수되지 않고 결과를 알 수 있어요.`}
              </Note>
              <Button title="같은 신청 다시 보내기" onPress={sendAgain} />
              <Button kind="soft" title="진행 중인 호출 확인하기" busy={live.busy} onPress={live.load} />
            </>
          ) : (
            <>
              {expired ? (
                <Note title="앞에서 보낸 신청은 접수되지 않았어요">
                  {`그 신청의 출발 가능 시각은 ${timeText(expired.body.ready_at)}이었어요. 다시 신청하면 출발 가능 시각을 새로 정해요.`}
                </Note>
              ) : null}
              <Button kind="plain" title="승차장·조건 변경" disabled={isSending} onPress={goBack} />
              <Button
                title={delay?.is_delayed ? '계속 신청하기' : '신청하기'} busy={isSending} disabled={!live.isReady || check?.kind !== 'READY' || !card} onPress={apply}
              />
            </>
          )}
        </>
      }>
      <Amount label="예상 대기" value={waiting.replace(/분$/, '')} unit={waiting.endsWith('분') ? '분' : ''} />
      <Rows
        items={[
          ['희망 승차장', pickupZone ? pickupZone.pickupZoneName : '정하지 않음', 'pin'],
          ...(walkSeconds === null ? [] : [['도보', `${minutes(walkSeconds)}분`, 'walk'] as [string, string, 'walk']]),
        ]}
      />
      <Rows
        items={[
          ['출발지', origin.name],
          ['목적지', destination.name],
          ['출발 가능 시각', pending ? timeText(pending.body.ready_at) : conditions.readyInMinutes ? `신청하고 ${conditions.readyInMinutes}분 뒤` : '지금'],
          ['탑승 조건', `중형 · 우리 일행 ${conditions.headcount}명만 · 성별 상관없음`],
          ['예상 요금', option?.min_fare_estimate_krw == null ? won(null) : `${won(option.min_fare_estimate_krw)}~`],
        ]}
      />
      {check?.kind === 'READY' && !pending ? <Text style={styles.sub}>{readyNote(check.party.readyAt, conditions.readyInMinutes)}</Text> : null}
      {delay?.is_delayed ? <Note title="신청은 24시간 가능하지만 매칭이 늦어질 수 있어요." /> : null}
      {estimating.error ? (
        <>
          <Note title="예상 대기와 요금을 볼 수 없어요">{`${estimating.error} 이대로 신청할 수는 있어요.`}</Note>
          <Button kind="soft" title="예상 다시 보기" onPress={loadEstimate} />
        </>
      ) : null}
      <LoadFailure failure={live.failure} busy={live.busy} onRetry={live.load} />
      {check?.kind === 'READY' && cards && sent?.kind !== 'UNKNOWN' ? (
        <>
          <Heading title="결제할 카드" />
          <View>
            {cards.map((one) => (
              <Check
                key={one.method_id} label={`${one.card_company} ${one.last_four}`} checked={one === card} disabled={isSending || !live.isReady}
                onChange={() => setMethodId(one.method_id)}
              />
            ))}
          </View>
          {cards.length === 0 ? (
            <>
              <Note title="등록한 카드가 없어요.">카드를 등록해야 신청할 수 있어요.</Note>
              <Button kind="soft" title="카드 등록하기" onPress={() => router.push('/me/pay')} />
            </>
          ) : null}
        </>
      ) : live.busy && !check && !pending ? (
        <ActivityIndicator color={color.primary} accessibilityLabel="일행과 카드를 확인하는 중" />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  sub: { fontSize: size.note, lineHeight: 19, color: color.sub },
});
