import { Button, Failure, Field, Note, Rows, Screen, color, digits } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, Text, View } from 'react-native';

import { EMPTY_PLAN, canChangePlan, createPlanSession, hasSameStops, moveStop, type PartyApi, type Plan, type Viewer } from './api';

// myParticipantId와 Viewer의 값은 초안 응답에 없다. 모르면 읽기만 할 수 있고 내 시간은 보여 주지 않는다
type Props = Viewer & { api: PartyApi; accountId: string; groupId: string; routePlanId?: string; myParticipantId?: string; onBack: () => void };
type Draft = { routePlanId: string; version: number; order: string[] };

const MAX_LIMIT_MINUTES = 120;
const NOT_GIVEN = '제공되지 않음';
const minutes = (seconds: number | null | undefined) =>
  seconds === null || seconds === undefined ? NOT_GIVEN : seconds ? `약 ${Math.ceil(seconds / 60)}분` : '없음';
const clock = (time: string | null | undefined) =>
  time ? new Date(time).toLocaleTimeString('ko-KR', { hour: 'numeric', minute: '2-digit' }) : NOT_GIVEN;

// 계정, 일행, 경로, 내 참여자 ID가 바뀌면 화면을 새로 만들어 앞의 내용이 남지 않게 한다
export function RoutesScreen(props: Props) {
  return <Routes key={JSON.stringify([props.accountId, props.groupId, props.routePlanId, props.myParticipantId])} {...props} />;
}

function Routes({ api, groupId, routePlanId, myParticipantId, isRepresentative, isGroupOnly, isBeforeRequest, onBack }: Props) {
  const viewer: Viewer = { isRepresentative, isGroupOnly, isBeforeRequest };
  const [state, setState] = useState(EMPTY_PLAN);
  const [session] = useState(() => createPlanSession(api, groupId, randomUUID, setState, myParticipantId));
  const [limit, setLimit] = useState('');
  useFocusEffect(
    useCallback(() => {
      const leave = session.enter();
      void session.load(routePlanId);
      return leave;
    }, [session, routePlanId]),
  );

  const { plan } = state;
  const isLimitValid = limit !== '' && Number(limit) <= MAX_LIMIT_MINUTES;
  return (
    <Screen title="일행 경로" subtitle="내리는 순서와 내 이동 시간을 확인하세요." onBack={onBack}>
      <Failure>{state.error}</Failure>
      {state.canReload || routePlanId ? (
        <Button kind="soft" title="다시 불러오기" busy={state.isLoading} disabled={state.isSending} onPress={() => void session.load(routePlanId)} />
      ) : null}
      {plan ? (
        <PlanDetail
          plan={plan} canChange={canChangePlan(plan, viewer)} isSending={state.isSending}
          onApply={(order) => session.edit(order, viewer)} onRestore={() => session.restore(viewer)}
        />
      ) : null}
      {!plan && state.isLoading ? <ActivityIndicator accessibilityLabel="불러오는 중" /> : null}
      {isRepresentative && isBeforeRequest ? (
        <>
          <Field
            label="우회 한도 (분)" value={limit} onChangeText={(text) => setLimit(digits(text))} keyboardType="number-pad" maxLength={3}
            editable={!state.isSending} hint={limit && !isLimitValid ? `${MAX_LIMIT_MINUTES}분까지 정할 수 있어요.` : undefined}
          />
          <Button title={plan ? '경로 새로 만들기' : '경로 만들기'} busy={state.isSending} disabled={!isLimitValid} onPress={() => void session.create(Number(limit))} />
        </>
      ) : !plan && !state.isLoading ? (
        <Note title="아직 볼 수 있는 경로가 없어요">대표가 경로를 만들면 볼 수 있어요.</Note>
      ) : null}
    </Screen>
  );
}

type DetailProps = {
  plan: Plan; canChange: boolean; isSending: boolean; onApply: (order: string[]) => Promise<void>; onRestore: () => Promise<void>;
};

function PlanDetail({ plan, canChange, isSending, onApply, onRestore }: DetailProps) {
  const [draft, setDraft] = useState<Draft | null>(null);
  const canMove = canChange && plan.hasAllParticipants;
  const mine = plan.stops.find((stop) => stop.isMine);
  const saved = plan.stops.map((stop) => stop.ref);
  // 고치는 사이 경로가 바뀌었거나 더는 고칠 수 없으면 고치던 순서를 버린다
  const isDraftValid = canMove && draft?.routePlanId === plan.routePlanId && draft.version === plan.version && hasSameStops(draft.order, plan);
  const order = draft && isDraftValid ? draft.order : saved;
  const isChanged = order.join() !== saved.join();
  const stops = order.map((ref) => plan.stops.find((stop) => stop.ref === ref)!);
  const move = (index: number, step: 1 | -1) => setDraft({ routePlanId: plan.routePlanId, version: plan.version, order: moveStop(order, index, step) });

  return (
    <>
      <Rows
        items={[
          ['내 도착', clock(mine?.arriveAt)],
          ['바로 갈 때', NOT_GIVEN], // 초안 응답에 없는 값이다
          ['더 걸리는 시간', minutes(mine?.detourSeconds)],
          ['전체 이동', minutes(plan.durationSeconds)],
          ['순서', plan.isRecommended === null ? NOT_GIVEN : plan.isRecommended ? '추천 순서' : '직접 바꾼 순서'],
        ]}
      />
      {canChange && !plan.hasAllParticipants ? (
        <Note title="지금은 순서를 바꿀 수 없어요">누가 내리는지 확인되지 않은 하차지가 있어요.</Note>
      ) : null}
      {stops.map((stop, i) => (
        <View key={stop.ref} style={styles.stop}>
          <View style={styles.stopText}>
            <Text style={styles.name}>
              {`${i + 1}. ${stop.isMine ? `${stop.name ?? '내 하차지'} (나)` : '일행 하차지'}${stop.participantIds.length > 1 ? ` · ${stop.participantIds.length}명` : ''}`}
            </Text>
            <Text style={styles.sub}>
              {isChanged ? `지금은 ${stop.sequence}번째 · 적용하면 시간을 다시 계산해요` : `도착 ${clock(stop.arriveAt)}`}
            </Text>
          </View>
          {canMove ? (
            <>
              <Button small kind="soft" title="위로" disabled={isSending || i === 0} onPress={() => move(i, -1)} />
              <Button small kind="soft" title="아래로" disabled={isSending || i === stops.length - 1} onPress={() => move(i, 1)} />
            </>
          ) : null}
        </View>
      ))}
      {isChanged ? (
        <>
          <Button title="이 순서로 적용" busy={isSending} onPress={() => void onApply(order)} />
          <Button kind="plain" title="바꾸기 취소" disabled={isSending} onPress={() => setDraft(null)} />
        </>
      ) : null}
      {canChange && plan.isRecommended === false ? <Button kind="soft" title="추천 순서로 되돌리기" busy={isSending} onPress={() => void onRestore()} /> : null}
    </>
  );
}

const styles = StyleSheet.create({
  stop: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  stopText: { flex: 1, minWidth: 0 },
  name: { fontSize: 15, fontWeight: '700', color: color.ink },
  sub: { marginTop: 4, fontSize: 13, color: color.sub },
});
