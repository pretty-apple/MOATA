import { Badge, Button, Choices, color, Heading, Note, Rows, Screen, size, Text } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useEffect, useState, useSyncExternalStore, type ReactNode } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { api, useSession } from '../../features/auth/api';
import { MainBar } from '../../features/entry/main-bar';
import { createPartyApi } from '../../features/party/api';
import { READY_MINUTES } from '../../features/party/readiness';
import { createPoolApi } from '../../features/pool/api';
import { LoadFailure } from '../../features/pool/controls';
import { useLive } from '../../features/pool/session';
import { LABELS, OPTIONS, limitText } from '../../features/pool/state';
import { rideFlow } from '../../features/ride-request/api';
import { choiceOf, conditionsOf, heldOf, isSameRide, readPartyPlan, readStart, readyNote, watchFlows, type Choice } from '../../features/ride-request/conditions';
import { confirmHref, partyRouteHref, PATHS, pickupZoneHref, type RideConditions, type RidePlan, type RideRoute } from '../../features/ride-request/handoff';
import { openParty, PartyStop, RestartRide } from '../../features/ride-request/restart';

const MODES: [RideConditions['mode'], string][] = [['PARTY_ONLY', '우리 일행끼리만 타기'], ['EXTERNAL_POOL', '다른 일행과 함께 타기']];
const TAXIS = [['MEDIUM', '중형'], ['LARGE', '대형 (준비 중)']] as const;
const READY = READY_MINUTES.map((value) => [value, value ? `${value}분 뒤` : '지금'] as const);
const LIMITS = [
  ['walkLimitMinutes', 'walk_limit_minutes'], ['waitLimitMinutes', 'wait_limit_minutes'], ['detourLimitMinutes', 'detour_limit_minutes'],
] as const;

/** P04 동승 조건. 고른 값은 이번 신청에만 쓰고 내 정보의 기본 동승 조건은 바꾸지 않는다. 다음은 P06이다. */
export default function Conditions() {
  const plan = readPartyPlan(useLocalSearchParams());
  const { tokens, session } = useSession();
  if (!tokens) return null;
  return plan ? <ConditionsForm key={JSON.stringify([session, plan])} session={session} plan={plan} /> : <RestartRide />;
}

function ConditionsForm({ session, plan }: { session: number; plan: RidePlan }) {
  const router = useRouter();
  const flow = rideFlow(session);
  const [party] = useState(() => createPartyApi(api.inSession(session)));
  const [pool] = useState(() => createPoolApi({ request: api.inSession(session) }));
  const [mode, setMode] = useState<RideConditions['mode']>('PARTY_ONLY');
  const [picked, setPicked] = useState<Partial<Choice>>({}); // 직접 고른 값만. 일행을 만들고 돌아와도 남는다
  useSyncExternalStore(watchFlows, () => flow.sent); // 앞에서 보낸 신청의 답이 이 화면을 보는 동안 올 수 있다
  const live = useLive(() => readStart(party, flow, () => pool.readPreferences()), true);

  const goBack = () => (router.canGoBack() ? router.back() : router.replace(PATHS.route));
  const { check, saved } = live.seen?.value ?? {};
  const pending = heldOf(flow, check);
  // 결과를 기다리던 신청이 이 화면을 보는 동안 거절되면 읽지 않고 둔 기본 조건이 필요하다
  const isSavedMissing = !!check && check.kind !== 'CALL' && !pending && !saved;
  useEffect(() => {
    if (isSavedMissing) void live.load();
  }, [isSavedMissing]);
  if (pending) {
    return (
      <Screen title="같이 타기 설정" onBack={goBack} bar={<MainBar active="택시 호출" />}>
        <Note title={flow.sent?.kind === 'SENDING' ? '앞에서 보낸 신청의 결과를 기다리고 있어요' : '앞에서 보낸 신청의 결과를 확인하지 못했어요'}>이미 접수됐을 수 있어요. 결과를 확인한 뒤에 새로 신청할 수 있어요.</Note>
        <Button title="신청 결과 확인하기" onPress={() => router.push(confirmHref(pending.plan, pending.conditions))} />
      </Screen>
    );
  }
  if (!check || !saved) {
    return (
      <Screen title="같이 타기 설정" onBack={goBack} bar={<MainBar active="택시 호출" />}>
        <LoadFailure failure={live.failure} busy={live.busy} onRetry={live.load} />
        {check?.kind === 'CALL' ? <PartyStop block={check} plan={plan} /> : null}
        {live.busy && check?.kind !== 'CALL' ? <ActivityIndicator color={color.primary} accessibilityLabel="일행과 동승 조건을 불러오는 중" /> : null}
      </Screen>
    );
  }

  const team = check.kind === 'READY' ? check.party : null;
  const isPool = mode === 'EXTERNAL_POOL';
  const isMember = team?.isRepresentative === false;
  const choice = choiceOf(saved, isMember ? {} : picked);
  const elsewhere = team && !isSameRide(team, plan) ? team.route : null;
  const conditions = team && !isPool && !elsewhere ? conditionsOf(team, choice) : null;
  const isLocked = !live.isReady;

  const next = () => {
    // 다시 조회하고 있거나 화면을 떠났으면 누른 버튼은 옛 일행의 것이다
    if (conditions && live.current() === live.seen) router.push(partyRouteHref(plan, conditions));
  };
  // 서버가 아는 두 위치로 되돌리고 승차장부터 다시 고른다. 앞의 승차장과 예상은 다른 여정의 것이다
  const restore = (route: RideRoute) => {
    flow.review = null;
    router.dismissTo(pickupZoneHref(route));
  };

  return (
    <Screen
      title="같이 타기 설정" subtitle={`${plan.origin.name}에서 ${plan.destination.name}까지 · ${plan.pickupZone?.pickupZoneName ?? '승차장 정하지 않음'}`} onBack={goBack} bar={<MainBar active="택시 호출" />}
      footer={<Button title="일행 경로 확인하기" busy={live.busy} disabled={!conditions || isLocked} onPress={next} />}>
      <Choices pill label="방식" items={MODES} value={mode} disabled={isLocked} onChange={setMode} />
      {isPool ? (
        <Note title="다른 일행과 함께 타기는 아직 신청할 수 없어요">
          {`중형 택시를 같은 성별끼리 최대 ${saved.maxSize}명이 타는 방식이에요. 대표의 동승 동의를 저장할 방법이 아직 없어요. 우리 일행끼리만 타기를 골라 주세요.`}
        </Note>
      ) : null}
      <View style={styles.section}>
        <Heading title="우리 일행" right={<Badge text={team ? `나 포함 ${team.acceptedIds.length}명` : check.kind === 'ALONE' ? '나 포함 1명' : '확인 필요'} />} />
        <Choices label="차종" items={TAXIS} value="MEDIUM" disabled={isLocked} isOff={(taxi) => taxi === 'LARGE'} onChange={() => {}} />
      </View>
      <Rows
        items={[
          ['다른 팀을 포함한 인원', isPool ? `최대 ${saved.maxSize}명` : team ? `우리 일행 ${team.acceptedIds.length}명만` : '우리 일행만', 'people'],
          ['성별', isPool ? '같은 성별끼리' : '상관없음', 'gender'],
        ]}
      />
      {isMember ? (
        <Note title="조건은 대표가 정해요">경로를 보고 본인 확인을 할 수 있어요. 경로 만들기와 순서 변경, 신청은 대표만 할 수 있어요.</Note>
      ) : (
        <>
          <Section title="출발 가능 시각">
            <Choices
              pill label="출발 가능 시각" items={READY} value={choice.readyInMinutes} disabled={isLocked}
              onChange={(value) => setPicked({ ...picked, readyInMinutes: value })}
            />
            {team ? <Text style={styles.sub}>{readyNote(team.readyAt, choice.readyInMinutes)}</Text> : null}
          </Section>
          {LIMITS.map(([name, field]) => (
            <Section key={name} title={LABELS[field]}>
              <Choices
                label={LABELS[field]} items={OPTIONS[field].map((value) => [value, limitText(field, value)] as const)} value={choice[name]} disabled={isLocked}
                isOff={(value) => name === 'waitLimitMinutes' && value <= choice.readyInMinutes} onChange={(value) => setPicked({ ...picked, [name]: value })}
              />
            </Section>
          ))}
          <Text style={styles.sub}>돌아가는 시간은 경로를 새로 만들 때 먼저 골라 둘 값이에요. 이미 만든 경로가 있으면 그 경로의 한도가 적용돼요.</Text>
          {choice.waitLimitMinutes <= choice.readyInMinutes ? <Note title="기다리는 시간을 다시 골라 주세요">출발 가능 시각보다 길어야 해요.</Note> : null}
        </>
      )}
      <Section title="일행 확인">
        {check.kind !== 'READY' ? <PartyStop block={check} plan={plan} /> : null}
        {elsewhere ? (
          <>
            <Note title="지금 고른 위치가 일행의 위치와 달라요">
              {`일행은 ${elsewhere.origin.name}에서 출발하고 내 하차지는 ${elsewhere.destination.name}이에요. 이 위치로 바꾸면 승차장부터 다시 골라요.`}
            </Note>
            <Button title="일행의 위치로 바꾸기" disabled={isLocked} onPress={() => restore(elsewhere)} />
          </>
        ) : null}
        {team?.pendingCount ? <Note title={`답을 기다리는 초대가 ${team.pendingCount}건 있어요`}>신청하면 기다리는 초대는 마감되고 수락한 사람끼리만 타요.</Note> : null}
        {team ? <Button kind="outline" title="일행 보기" onPress={() => openParty(router, plan)} /> : null}
      </Section>
    </Screen>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <View style={styles.section}>
      <Heading title={title} />
      {children}
    </View>
  );
}

const styles = StyleSheet.create({
  section: { gap: 10 },
  sub: { fontSize: size.note, lineHeight: 19, color: color.sub },
});
