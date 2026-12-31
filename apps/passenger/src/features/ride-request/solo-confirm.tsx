import { Amount, Button, Check, Choices, Failure, Heading, Note, Rows, Screen, useIdempotencyKey, useTask, color } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { api } from '../auth/api';
import { MainBar } from '../entry/main-bar';
import { READY_MINUTES } from '../party/readiness';
import { createCall, getRouteEstimate, inSession, listCards, listZoneEstimates, type Card, type RouteEstimate } from './api';
import { createApply, createdCall, ON_SITE, payableMethod, pickMethod } from './call';
import { minutes, won } from './format';
import { matchingHref, PATHS, SOLO_HEADCOUNTS, soloConditions, type RideConditions, type RidePlan } from './handoff';
import { openOnly } from './restart';

const readyText = (ready: number) => (ready ? `${ready}분 뒤` : '지금');

// 휴대폰 시계가 틀려도 서버가 받는 준비 시각이 되게 한다
const now = () => api.clock.past() ?? Date.now();

/** P07의 혼자 타기. P04를 거치지 않아 인원과 출발 시각을 여기서 고른다. */
export function SoloConfirm({ session, plan, conditions: given }: { session: number; plan: RidePlan; conditions: RideConditions }) {
  const router = useRouter();
  const [conditions, setConditions] = useState(given);
  const [path, setPath] = useState<RouteEstimate | null>(null);
  const [walkSeconds, setWalkSeconds] = useState<number | null>(null);
  const [cards, setCards] = useState<Card[] | null>(null);
  const [methodId, setMethodId] = useState('');
  const estimating = useTask();
  const loadingCards = useTask();
  const applying = useTask();
  const keyOf = useIdempotencyKey();
  const [send] = useState(() => inSession(session));
  const [post] = useState(() => createApply((body) => createCall(body, keyOf(body), send), now));
  const { origin, destination, pickupZone } = plan;
  const chosen = payableMethod(pickMethod(methodId, cards), conditions.readyInMinutes);

  const loadEstimate = () => estimating.run(async () => setPath(await getRouteEstimate(plan)));
  const loadCards = () => loadingCards.run(async () => setCards(await listCards(send)));
  const loadWalk = async () => {
    const found = pickupZone && (await listZoneEstimates(origin, send).catch(() => null))?.items.find((one) => one.pickup_zone_id === pickupZone.pickupZoneId);
    setWalkSeconds(found ? found.walk_seconds : null);
  };
  useFocusEffect(
    useCallback(() => {
      void loadEstimate();
      void loadCards();
      void loadWalk();
    }, []),
  );

  const apply = () => applying.run(async () => openOnly(router, matchingHref(createdCall(await post(plan, conditions, chosen)))));
  const goBack = () => (router.canGoBack() ? router.back() : router.replace(PATHS.route));

  const fare = won(path?.options.find((one) => one.taxi_type === conditions.taxiType)?.fare_estimate_krw);

  return (
    <Screen
      title="신청 내용을 확인해 주세요" onBack={goBack} bar={<MainBar active="택시 호출" />}
      footer={
        <>
          <Failure>{applying.error}</Failure>
          <Button kind="plain" title="승차장 변경" disabled={applying.busy} onPress={goBack} />
          <Button title="신청하기" busy={applying.busy} disabled={!chosen} onPress={apply} />
        </>
      }>
      <Amount label="예상 요금" value={fare.replace(/원$/, '')} unit={fare.endsWith('원') ? '원' : ''} />
      <View style={styles.section}>
        <Heading title="타는 사람 (나 포함)" />
        <Choices
          label="타는 사람 (나 포함)" items={SOLO_HEADCOUNTS.map((count) => [count, `${count}명`] as const)} value={conditions.headcount} disabled={applying.busy}
          onChange={(count) => setConditions(soloConditions(count, conditions.readyInMinutes))}
        />
      </View>
      <View style={styles.section}>
        <Heading title="출발 가능 시각" />
        <Choices
          pill label="출발 가능 시각" items={READY_MINUTES.map((ready) => [ready, readyText(ready)] as const)} value={conditions.readyInMinutes} disabled={applying.busy}
          onChange={(ready) => setConditions(soloConditions(conditions.headcount, ready))}
        />
      </View>
      <Rows
        items={[
          ['희망 승차장', pickupZone ? pickupZone.pickupZoneName : '정하지 않음', 'pin'],
          ...(walkSeconds === null ? [] : [['도보', `${minutes(walkSeconds)}분`, 'walk'] as [string, string, 'walk']]),
        ]}
      />
      <Rows
        items={[
          ['호출 방식', '일반 호출'],
          ['출발지', origin.name],
          ['목적지', destination.name],
          ['출발 가능 시각', conditions.readyInMinutes ? `신청하고 ${readyText(conditions.readyInMinutes)}` : '지금'],
          ['탑승 조건', `일반 택시 · ${conditions.headcount}명`],
          // 혼자 타기의 예상 대기는 서버가 아직 주지 않는다. 언제까지 찾는지만 알린다
          ['택시 찾는 시간', `신청하고 최대 ${conditions.waitLimitMinutes}분`],
        ]}
      />
      {estimating.error ? (
        <>
          <Note title="예상 요금을 볼 수 없어요">{`${estimating.error} 이대로 신청할 수는 있어요.`}</Note>
          <Button kind="soft" title="예상 다시 보기" onPress={loadEstimate} />
        </>
      ) : null}
      <Heading title="결제 방법" />
      <View>
        <Check
          label="현장 결제 (내릴 때 기사님께 내기)" checked={chosen === ON_SITE} disabled={applying.busy || conditions.readyInMinutes > 0}
          onChange={() => setMethodId(ON_SITE)}
        />
        {cards?.map((card) => (
          <Check
            key={card.method_id} label={`${card.card_company} ${card.last_four}`} checked={chosen === card.method_id} disabled={applying.busy}
            onChange={() => setMethodId(card.method_id)}
          />
        ))}
      </View>
      {conditions.readyInMinutes ? <Note title="현장 결제는 지금 출발할 때만 쓸 수 있어요." /> : null}
      {cards?.length === 0 ? (
        <>
          <Note title="등록한 카드가 없어요.">카드로 내려면 카드를 등록해 주세요.</Note>
          <Button kind="soft" title="카드 등록하기" onPress={() => router.push('/me/pay')} />
        </>
      ) : null}
      {loadingCards.error ? (
        <>
          <Failure>{`카드를 불러오지 못했어요. ${loadingCards.error}`}</Failure>
          <Button kind="soft" title="카드 다시 불러오기" onPress={loadCards} />
        </>
      ) : loadingCards.busy && !cards ? (
        <ActivityIndicator color={color.primary} accessibilityLabel="카드를 불러오는 중" />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({ section: { gap: 10 } });
