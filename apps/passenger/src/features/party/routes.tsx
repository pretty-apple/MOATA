import { Button, Check, Failure, Note, Rows, Screen, color } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, Text, View } from 'react-native';

import { EMPTY_PLAN, createPlanSession, moveStop, type PartyApi, type Plan, type Viewer } from './api';

import { canReview, nextConditions, type Ride } from './readiness';

// myParticipantId와 Viewer의 값은 경로 응답에 없어 여는 쪽이 일행 조회로 확인해 준다. 모르면 신청으로 넘어가기를 막고 내 시간은 보여 주지 않는다.
// 순서 변경은 일행의 최신 경로 조회가 허용한 때만 연다. 만들기와 본인 확인은 서버가 대표인지·일행인지·접수 전인지를 직접 검사하므로, 아니라고 알려진 때만 숨긴다
type Props = Viewer & { ride?: Ride; api: PartyApi; accountId: string; groupId: string; routePlanId?: string; myParticipantId?: string; onBack: () => void };
type StopEditor = ReturnType<ReturnType<typeof createPlanSession>['stopEditor']>;
type Draft = { order: string[]; isCurrent: () => boolean };

const LIMIT_MINUTES = [3, 6, 10]; // 서버가 받는 우회 한도
const NOT_GIVEN = '제공되지 않음';
const minutes = (seconds: number | null | undefined) =>
  seconds === null || seconds === undefined ? NOT_GIVEN : seconds ? `약 ${Math.ceil(seconds / 60)}분` : '없음';
const clock = (time: string | null | undefined) =>
  time ? new Date(time).toLocaleTimeString('ko-KR', { hour: 'numeric', minute: '2-digit' }) : NOT_GIVEN;

// 계정, 일행, 경로, 내 참여자 ID가 바뀌면 화면을 새로 만들어 앞의 내용이 남지 않게 한다
export function RoutesScreen(props: Props) {
  return <Routes key={JSON.stringify([props.accountId, props.groupId, props.routePlanId, props.myParticipantId, props.ride?.readyInMinutes, !!props.ride, props.isRepresentative, props.isGroupOnly, props.isBeforeRequest])} {...props} />;
}

function Routes({ api, groupId, ride, routePlanId: initialId, myParticipantId, isRepresentative, isGroupOnly, isBeforeRequest, onBack }: Props) {
  const routePlanId = ride ? undefined : initialId;
  const viewer: Viewer = { isRepresentative, isGroupOnly, isBeforeRequest };
  const [state, setState] = useState(EMPTY_PLAN);
  const [session] = useState(() => createPlanSession(api, groupId, randomUUID, setState, myParticipantId));
  const [limit, setLimit] = useState(() => LIMIT_MINUTES.find((one) => one === ride?.detourLimitMinutes));
  useFocusEffect(
    useCallback(() => {
      const leave = session.enter();
      void session.load(routePlanId);
      return leave;
    }, [session, routePlanId]),
  );

  const { plan } = state;
  const confirmation = plan?.confirmation;
  const isEveryoneConfirmed = !!confirmation && confirmation.confirmed === confirmation.total;
  const isRoleKnown = isRepresentative !== undefined && isBeforeRequest !== undefined;
  return (
    <Screen title="일행 경로" subtitle="내리는 순서와 내 이동 시간을 확인하세요." onBack={onBack}>
      <Failure>{state.error}</Failure>
      {state.canReload || routePlanId ? (
        <Button kind="soft" title="다시 불러오기" busy={state.isLoading} disabled={state.isSending} onPress={() => void session.load(routePlanId)} />
      ) : null}
      {plan ? (
        <PlanDetail plan={plan} editor={session.stopEditor(state, viewer)} isSending={state.isSending} />
      ) : null}
      {plan ? (
        <Button kind="soft" title="이 경로 상세 다시 확인" busy={state.isLoading} disabled={state.isSending} onPress={() => void session.detail()} />
      ) : null}
      {confirmation && !confirmation.mine && isBeforeRequest !== false ? (
        <Button title="이 경로로 갈게요" busy={state.isSending} disabled={state.isLoading} onPress={() => void session.confirm()} />
      ) : null}
      {plan && ride && canReview(state, viewer, ride.readyInMinutes) ? (
        <Button title="신청 내용 확인하기" onPress={() => void session.review(plan, current => {
          const next = nextConditions(plan, current, viewer, ride.readyInMinutes);
          return !!next && !!current.plan && ride.openReview(next, current.plan) !== false;
        })} />
      ) : null}
      {ride && isEveryoneConfirmed && !isRoleKnown ? (
        <Note title="일행 모두 경로를 확인했어요">대표인지 아직 확인할 수 없어 이 화면에서는 신청으로 넘어갈 수 없어요.</Note>
      ) : null}
      {ride && isEveryoneConfirmed && isRepresentative === false ? <Note title="일행 모두 경로를 확인했어요">이제 대표가 신청할 수 있어요.</Note> : null}
      {!plan && state.isLoading ? <ActivityIndicator accessibilityLabel="불러오는 중" /> : null}
      {isRepresentative !== false && isBeforeRequest !== false && state.canCreate ? (
        <>
          <Note title="아직 만든 경로가 없어요">대표만 경로를 만들 수 있어요. 많이 돌아가도 괜찮은 시간을 골라 주세요.</Note>
          {LIMIT_MINUTES.map((one) => (
            <Check key={one} label={`최대 ${one}분 더 걸려도 괜찮아요`} checked={limit === one} disabled={state.isSending} onChange={() => setLimit(one)} />
          ))}
          <Button
            title="경로 만들기" busy={state.isSending} disabled={limit === undefined}
            onPress={() => { if (limit !== undefined) void session.create(limit); }}
          />
        </>
      ) : state.canCreate ? (
        <Note title="아직 볼 수 있는 경로가 없어요">대표가 경로를 만들면 볼 수 있어요.</Note>
      ) : null}
    </Screen>
  );
}

type DetailProps = {
  plan: Plan; editor: StopEditor; isSending: boolean;
};

function PlanDetail({ plan, editor, isSending }: DetailProps) {
  const [draft, setDraft] = useState<Draft | null>(null);
  const canMove = !!editor && plan.hasAllParticipants;
  const mine = plan.stops.find((stop) => stop.isMine);
  const saved = plan.stops.map((stop) => stop.ref);
  // draft가 있으면 순서를 고치는 중이다. 고치는 사이 경로가 바뀌었거나 더는 고칠 수 없으면 고치던 순서를 버리고 닫는다
  const isEditing = canMove && draft?.isCurrent();
  if (draft && !isEditing) setDraft(null); // 권한이 돌아와도 저절로 다시 열리지 않게 지운다
  const order = draft && isEditing ? draft.order : saved;
  const isChanged = order.join() !== saved.join();
  const stops = order.map((ref) => plan.stops.find((stop) => stop.ref === ref)!);
  const edit = (next: string[]) => {
    if (editor?.canUse()) setDraft({ order: next, isCurrent: editor.isCurrent });
  };
  const move = (index: number, step: 1 | -1) => edit(moveStop(order, index, step));

  return (
    <>
      <Rows
        items={[
          ['내 도착', clock(mine?.arriveAt)],
          ['일행끼리 탈 때 예상 금액', plan.myFareEstimateKrw === null ? NOT_GIVEN : `${plan.myFareEstimateKrw.toLocaleString('ko-KR')}원`],
          ['경로 확인', plan.confirmation ? `${plan.confirmation.confirmed}/${plan.confirmation.total}명 · ${plan.confirmation.mine ? '내 확인 완료' : '내 확인 필요'}` : NOT_GIVEN],
          ['바로 갈 때', NOT_GIVEN], // 초안 응답에 없는 값이다
          ['더 걸리는 시간', minutes(mine?.detourSeconds)],
          ['전체 이동', minutes(plan.durationSeconds)],
          ['순서', plan.isRecommended === null ? NOT_GIVEN : plan.isRecommended ? '추천 순서' : '직접 바꾼 순서'],
        ]}
      />
      {editor && !plan.hasAllParticipants ? (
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
          {isEditing ? (
            <>
              <Button small kind="soft" title="위로" disabled={isSending || i === 0} onPress={() => move(i, -1)} />
              <Button small kind="soft" title="아래로" disabled={isSending || i === stops.length - 1} onPress={() => move(i, 1)} />
            </>
          ) : null}
        </View>
      ))}
      {canMove && !isEditing ? <Button kind="soft" title="하차 순서 변경" disabled={isSending} onPress={() => edit(saved)} /> : null}
      {isEditing ? (
        <>
          <Button title="이 순서로 적용" busy={isSending} disabled={!isChanged} onPress={() => void editor?.edit(order)} />
          <Button kind="plain" title="바꾸기 취소" disabled={isSending} onPress={() => setDraft(null)} />
        </>
      ) : null}
      {/* 참여자를 확인하지 못해 순서 변경을 열 수 없어도 추천 복원은 할 수 있다 */}
      {editor && (isEditing || !plan.hasAllParticipants) && plan.isRecommended === false ? <Button kind="soft" title="추천 순서로 되돌리기" busy={isSending} onPress={() => void editor.restore()} /> : null}
    </>
  );
}

const styles = StyleSheet.create({
  stop: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  stopText: { flex: 1, minWidth: 0 },
  name: { fontSize: 15, fontWeight: '700', color: color.ink },
  sub: { marginTop: 4, fontSize: 13, color: color.sub },
});
