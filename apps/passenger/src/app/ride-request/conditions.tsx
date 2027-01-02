import { Badge, Button, Choices, color, Failure, Heading, Note, Rows, Screen, size, Text, useTask } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useEffect, useState, useSyncExternalStore, type ReactNode } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { api, useSession } from '../../features/auth/api';
import { MainBar } from '../../features/entry/main-bar';
import { createPartyApi, type Mode } from '../../features/party/api';
import { createPoolApi } from '../../features/pool/api';
import { LoadFailure } from '../../features/pool/controls';
import { useLive } from '../../features/pool/session';
import { LABELS, OPTIONS, limitText } from '../../features/pool/state';
import { rideFlow } from '../../features/ride-request/api';
import {
  canAgree, choiceOf, conditionsOf, consentProblem, createConsent, heldOf, isSameRide, othersToAgree, readPartyPlan, readStart, watchFlows, type Choice, type Party,
} from '../../features/ride-request/conditions';
import { conditionsHref, confirmHref, partyRouteHref, PATHS, type RideRoute } from '../../features/ride-request/handoff';
import { openParty, PartyStop, RestartRide } from '../../features/ride-request/restart';

const MODES: [Mode, string][] = [['PARTY_ONLY', '우리 일행끼리만 타기'], ['EXTERNAL_POOL', '다른 일행과 함께 타기']];
const TAXIS = [['MEDIUM', '중형'], ['LARGE', '대형 (준비 중)']] as const;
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

function ConditionsForm({ session, plan }: { session: number; plan: RideRoute }) {
  const router = useRouter();
  const flow = rideFlow(session);
  const [party] = useState(() => createPartyApi(api.inSession(session)));
  const [pool] = useState(() => createPoolApi({ request: api.inSession(session) }));
  const [agree] = useState(() => createConsent(party, randomUUID));
  const agreeing = useTask();
  const [problem, setProblem] = useState<string | null>(null);
  const [pickedMode, setMode] = useState<Mode | null>(null);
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
  const partyMode = team?.mode ?? (check.kind === 'ALONE' ? 'PARTY_ONLY' : null);
  const mode = pickedMode ?? partyMode ?? 'PARTY_ONLY';
  const isOtherMode = partyMode !== null && mode !== partyMode;
  const isPool = mode === 'EXTERNAL_POOL';
  const isMember = team?.isRepresentative === false;
  const choice = choiceOf(saved, isMember ? {} : isPool ? { ...picked, detourLimitMinutes: saved.detourLimitMinutes } : picked);
  const elsewhere = team && !isSameRide(team, plan) ? team.route : null;
  const conditions = team && !isOtherMode && !elsewhere ? conditionsOf(team, choice, saved.maxSize) : null;
  const isFull = !!team && !isOtherMode && !elsewhere && !conditions;
  const needsMine = !!team && !isOtherMode && canAgree(team);
  const isLocked = !live.isReady || agreeing.busy;

  const next = () => {
    // 다시 조회하고 있거나 화면을 떠났으면 누른 버튼은 옛 일행의 것이다
    if (conditions && !needsMine && live.current() === live.seen) router.push(partyRouteHref(plan, conditions));
  };
  const consent = (shown: Party) => {
    if (live.current() !== live.seen) return;
    void agreeing.run(async () => {
      setProblem(null);
      try {
        await agree(shown);
      } catch (e) {
        setProblem(consentProblem(e, shown));
        throw e;
      } finally {
        await live.load();
      }
    });
  };
  // 서버가 아는 두 위치로 이 화면을 새로 연다. 앞에서 확인한 경로는 다른 여정의 것이다
  const restore = (route: RideRoute) => {
    flow.review = null;
    router.replace(conditionsHref(route));
  };

  return (
    <Screen
      title="같이 타기 설정" subtitle={`${plan.origin.name}에서 ${plan.destination.name}까지`} onBack={goBack} bar={<MainBar active="택시 호출" />}
      footer={<Button title="일행 경로 확인하기" busy={live.busy} disabled={!conditions || needsMine || isLocked} onPress={next} />}>
      <Choices pill label="방식" items={MODES} value={mode} disabled={isLocked} onChange={setMode} />
      {isPool ? (
        <Note title="본인 확인을 마친 같은 성별끼리 타요">
          우리 일행은 나를 포함해 2명까지예요. 혼자여도 먼저 일행을 만들고, 일행 모두 다른 일행과 함께 타는 데 동의해야 신청할 수 있어요.
        </Note>
      ) : null}
      <View style={styles.section}>
        <Heading title="우리 일행" right={<Badge text={team ? `나 포함 ${team.acceptedIds.length}명` : check.kind === 'ALONE' ? '나 포함 1명' : '확인 필요'} />} />
        <Choices label="차종" items={TAXIS} value="MEDIUM" disabled={isLocked} isOff={(taxi) => taxi === 'LARGE'} onChange={() => {}} />
      </View>
      <Rows
        items={[
          ['다른 팀을 포함한 인원', isPool ? `최대 ${conditions?.maxSize ?? saved.maxSize}명` : team ? `우리 일행 ${team.acceptedIds.length}명만` : '우리 일행만', 'people'],
          ['성별', isPool ? '같은 성별끼리' : '상관없음', 'gender'],
        ]}
      />
      {isMember ? (
        <Note title="조건은 대표가 정해요">경로를 보고 본인 확인을 할 수 있어요. 경로 만들기와 순서 변경, 신청은 대표만 할 수 있어요.</Note>
      ) : (
        <>
          {LIMITS.filter(([name]) => !isPool || name !== 'detourLimitMinutes').map(([name, field]) => (
            <Section key={name} title={LABELS[field]}>
              <Choices
                label={LABELS[field]} items={OPTIONS[field].map((value) => [value, limitText(field, value)] as const)} value={choice[name]} disabled={isLocked}
                onChange={(value) => setPicked({ ...picked, [name]: value })}
              />
            </Section>
          ))}
          <Text style={styles.sub}>
            {isPool ? `돌아가는 시간은 기본 동승 조건에 저장한 최대 ${saved.detourLimitMinutes}분으로 신청해요.`
              : '돌아가는 시간은 경로를 새로 만들 때 먼저 골라 둘 값이에요. 이미 만든 경로가 있으면 그 경로의 한도가 적용돼요.'}
          </Text>
        </>
      )}
      <Section title="일행 확인">
        {isOtherMode ? <PartyStop block={{ kind: 'MODE' }} plan={plan} mode={mode} /> : check.kind !== 'READY' ? <PartyStop block={check} plan={plan} mode={mode} /> : null}
        {isFull ? (
          <>
            <Note title="다른 일행이 탈 자리가 없어요">{`함께 타는 최대 인원이 ${saved.maxSize}명으로 저장돼 있어요. 기본 동승 조건에서 3명으로 바꾸면 신청할 수 있어요.`}</Note>
            <Button title="기본 동승 조건 바꾸기" onPress={() => router.push('/me/pool-preferences')} />
          </>
        ) : null}
        {elsewhere ? (
          <>
            <Note title="지금 고른 위치가 일행의 위치와 달라요">
              {`일행은 ${elsewhere.origin.name}에서 출발하고 내 하차지는 ${elsewhere.destination.name}이에요. 이 위치로 바꾸면 조건을 처음부터 다시 골라요.`}
            </Note>
            <Button title="일행의 위치로 바꾸기" disabled={isLocked} onPress={() => restore(elsewhere)} />
          </>
        ) : null}
        {team?.pendingCount ? <Note title={`답을 기다리는 초대가 ${team.pendingCount}건 있어요`}>신청하면 기다리는 초대는 마감되고 수락한 사람끼리만 타요.</Note> : null}
        {team ? <Button kind="outline" title="일행 보기" onPress={() => openParty(router, plan)} /> : null}
      </Section>
      {team && isPool && !isOtherMode ? (
        <Section title="함께 타기 동의">
          <Consent team={team} busy={agreeing.busy} disabled={isLocked} error={agreeing.error} problem={problem} onAgree={() => consent(team)} onReload={live.load} />
        </Section>
      ) : null}
    </Screen>
  );
}

function Consent({ team, busy, disabled, error, problem, onAgree, onReload }: {
  team: Party; busy: boolean; disabled: boolean; error: string; problem: string | null; onAgree: () => void; onReload: () => void;
}) {
  const others = othersToAgree(team);
  return (
    <>
      {canAgree(team) ? (
        <>
          <Note title="다른 일행과 함께 타는 데 동의해 주세요">동의하지 않으면 신청되지 않아요. 일행이 바뀌면 앞의 동의는 지워지고 다시 동의해야 해요.</Note>
          {problem ? <Note title="아직 동의를 저장하지 못했어요">{problem}</Note> : <Failure>{error}</Failure>}
          <Button title="동의하기" busy={busy} disabled={disabled} onPress={onAgree} />
        </>
      ) : null}
      {others.length ? (
        <>
          <Note title={`${others.join(', ')}님의 동의를 기다리고 있어요`}>그 사람이 자기 앱의 같이 타기 설정에서 직접 동의해야 해요. 기다리는 동안 경로는 먼저 확인할 수 있어요.</Note>
          <Button kind="soft" title="동의했는지 다시 확인하기" disabled={disabled} onPress={onReload} />
        </>
      ) : canAgree(team) ? null : <Note title={team.acceptedIds.length === 1 ? '동의했어요' : '일행 모두 동의했어요'} />}
    </>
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
