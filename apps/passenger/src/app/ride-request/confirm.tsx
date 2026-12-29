import { Button, Check, color, Failure, Note, Rows, Screen, useIdempotencyKey, useTask } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, Text, View } from 'react-native';

import { READY_MINUTES } from '../../features/party/readiness';
import { createCall, getPoolEstimate, getRouteEstimate, listCards, listZoneEstimates, type Card, type PoolEstimate, type RouteEstimate } from '../../features/ride-request/api';
import { createApply, createdCall, isRouteConflict } from '../../features/ride-request/call';
import { minuteRange, minutes, won } from '../../features/ride-request/format';
import { matchingHref, partyRouteHref, PATHS, readRideConditions, readRidePlan, SOLO_HEADCOUNTS, soloConditions, type RideConditions, type RidePlan } from '../../features/ride-request/handoff';
import { RestartRide } from '../../features/ride-request/restart';

const TAXI = { MEDIUM: '중형', LARGE: '대형' };
const readyText = (minutes: number) => (minutes ? `${minutes}분 뒤` : '지금');

/** P07 신청 전 지연 안내 */
export default function Confirm() {
  const params = useLocalSearchParams();
  const plan = readRidePlan(params);
  const conditions = readRideConditions(params);
  return plan && conditions ? <ConfirmRide key={JSON.stringify([plan, conditions])} plan={plan} conditions={conditions} /> : <RestartRide />;
}

function ConfirmRide({ plan, conditions: given }: { plan: RidePlan; conditions: RideConditions }) {
  const router = useRouter();
  const [conditions, setConditions] = useState(given); // 혼자 타기는 P04를 거치지 않아 인원과 출발 시각을 여기서 고른다
  const [estimate, setEstimate] = useState<PoolEstimate | null>(null);
  const [path, setPath] = useState<RouteEstimate | null>(null);
  const [walkSeconds, setWalkSeconds] = useState<number | null>(null);
  const [cards, setCards] = useState<Card[] | null>(null);
  const [methodId, setMethodId] = useState('');
  const [isRouteChanged, setIsRouteChanged] = useState(false);
  const estimating = useTask();
  const loadingCards = useTask();
  const applying = useTask();
  const keyOf = useIdempotencyKey();
  const [send] = useState(() => createApply((body) => createCall(body, keyOf(body))));
  const { origin, destination, pickupZone } = plan;
  const isSolo = conditions.mode === 'SOLO';

  const loadEstimate = () =>
    estimating.run(async () => {
      if (isSolo) setPath(await getRouteEstimate(plan));
      else setEstimate(await getPoolEstimate(plan, conditions.headcount, conditions.taxiType));
    });
  const loadCards = () =>
    loadingCards.run(async () => {
      const mine = await listCards();
      setCards(mine);
      setMethodId((old) => (mine.find((card) => card.method_id === old) ?? mine.find((card) => card.is_default) ?? mine[0])?.method_id ?? '');
    });
  const loadWalk = async () => {
    const found = pickupZone && (await listZoneEstimates(origin).catch(() => null))?.items.find((one) => one.pickup_zone_id === pickupZone.pickupZoneId);
    setWalkSeconds(found ? found.walk_seconds : null);
  };
  useFocusEffect(
    useCallback(() => {
      void loadEstimate();
      void loadCards();
      void loadWalk();
    }, []),
  );

  const apply = () =>
    applying.run(async () => {
      const call = await send(plan, conditions, methodId).catch((e: unknown) => {
        if (!conditions.groupId || !isRouteConflict(e)) throw e;
        return null;
      });
      if (!call) return setIsRouteChanged(true);
      const next = matchingHref(createdCall(call));
      // 신청이 끝나면 뒤로 가도 신청 화면으로 돌아오지 않게 앞의 화면을 모두 닫는다
      if (!router.canDismiss()) return router.replace(next);
      router.dismissAll();
      router.push(next);
    });

  const delay = estimate?.delay_notice;
  const option = estimate?.options.find((one) => one.mode === conditions.mode);
  const waiting = delay ? minuteRange(delay.wait_min_seconds, delay.wait_max_seconds) : option?.wait_seconds == null ? '확인 중' : `${minutes(option.wait_seconds)}분`;
  const soloFare = path?.options.find((one) => one.taxi_type === conditions.taxiType)?.fare_estimate_krw;
  const terms = isSolo ? `일반 택시 · ${conditions.headcount}명` : [
    TAXI[conditions.taxiType], `우리 일행 ${conditions.headcount}명`, conditions.maxSize ? `최대 ${conditions.maxSize}명` : '',
    conditions.genderRule === 'SAME_GENDER' ? '동성만' : '',
  ].filter(Boolean).join(' · ');
  return (
    <Screen
      title={delay?.is_delayed ? '평소보다 오래 걸려요' : '신청 내용을 확인해 주세요'} subtitle={(delay?.is_delayed && delay.reason) || undefined}
      onBack={() => (router.canGoBack() ? router.back() : router.replace(PATHS.route))}
      footer={
        <>
          <Failure>{applying.error}</Failure>
          <Button kind="plain" title={isSolo ? '승차장 변경' : '승차장·조건 변경'} disabled={applying.busy} onPress={() => (router.canGoBack() ? router.back() : router.replace(PATHS.route))} />
          {isRouteChanged ? (
            // 이 화면을 닫고 연다. 뒤로 가기로 옛 경로를 다시 신청하지 않게 한다
            <Button title="일행 경로 다시 확인하기" onPress={() => router.dismissTo(partyRouteHref(plan, conditions))} />
          ) : (
            <Button title={delay?.is_delayed ? '계속 신청하기' : '신청하기'} busy={applying.busy} disabled={!methodId} onPress={apply} />
          )}
        </>
      }>
      {isRouteChanged ? <Note title="경로가 바뀌었어요">일행 모두 새 경로를 확인한 뒤 다시 신청해 주세요.</Note> : null}
      {isSolo ? (
        <>
          <Text accessibilityRole="header" style={styles.heading}>타는 사람 (나 포함)</Text>
          <View style={styles.choices}>
            {SOLO_HEADCOUNTS.map((count) => (
              <Button
                key={count} small kind={conditions.headcount === count ? 'primary' : 'soft'} title={`${count}명`} disabled={applying.busy}
                onPress={() => setConditions(soloConditions(count, conditions.readyInMinutes))}
              />
            ))}
          </View>
          <Text accessibilityRole="header" style={styles.heading}>출발 가능 시각</Text>
          <View style={styles.choices}>
            {READY_MINUTES.map((ready) => (
              <Button
                key={ready} small kind={conditions.readyInMinutes === ready ? 'primary' : 'soft'} title={readyText(ready)} disabled={applying.busy}
                onPress={() => setConditions(soloConditions(conditions.headcount, ready))}
              />
            ))}
          </View>
        </>
      ) : null}
      <Rows
        items={[
          ...(isSolo ? [['호출 방식', '일반 호출'] as [string, string]] : []),
          ['출발지', origin.name],
          ['목적지', destination.name],
          ['희망 승차장', pickupZone ? pickupZone.pickupZoneName : '정하지 않음'],
          ['출발 가능 시각', conditions.readyInMinutes ? `신청하고 ${readyText(conditions.readyInMinutes)}` : '지금'],
          ['탑승 조건', terms],
          // 혼자 타기의 예상 대기는 서버가 아직 주지 않는다. 언제까지 찾는지만 알린다
          isSolo ? ['택시 찾는 시간', `신청하고 최대 ${conditions.waitLimitMinutes}분`] : ['예상 대기', waiting],
          ...(walkSeconds === null ? [] : [['도보', `${minutes(walkSeconds)}분`] as [string, string]]),
          ['예상 요금', isSolo ? won(soloFare) : option?.min_fare_estimate_krw == null ? won(null) : `${won(option.min_fare_estimate_krw)}~`],
        ]}
      />
      {delay?.is_delayed ? <Note title="신청은 24시간 가능하지만 매칭이 늦어질 수 있어요." /> : null}
      {estimating.error ? (
        <>
          <Note title={isSolo ? '예상 요금을 볼 수 없어요' : '예상 대기와 요금을 볼 수 없어요'}>{`${estimating.error} 이대로 신청할 수는 있어요.`}</Note>
          <Button kind="soft" title="예상 다시 보기" onPress={loadEstimate} />
        </>
      ) : null}
      <Text accessibilityRole="header" style={styles.heading}>결제할 카드</Text>
      {cards?.map((card) => (
        <Check
          key={card.method_id} label={`${card.card_company} ${card.last_four}`} checked={methodId === card.method_id} disabled={applying.busy}
          onChange={() => setMethodId(card.method_id)}
        />
      ))}
      {cards?.length === 0 ? <Note title="등록한 카드가 없어요.">카드를 등록해야 신청할 수 있어요.</Note> : null}
      {loadingCards.error ? (
        <>
          <Failure>{`카드를 불러오지 못해 아직 신청할 수 없어요. ${loadingCards.error}`}</Failure>
          <Button kind="soft" title="카드 다시 불러오기" onPress={loadCards} />
        </>
      ) : loadingCards.busy && !cards ? (
        <ActivityIndicator accessibilityLabel="카드를 불러오는 중" />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  heading: { fontSize: 17, fontWeight: '700', color: color.ink },
  choices: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
});
