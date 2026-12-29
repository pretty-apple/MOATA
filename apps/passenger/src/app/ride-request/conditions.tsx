import { Button, Check, color, Note, Rows, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState, useSyncExternalStore, type ReactNode } from 'react';
import { ActivityIndicator, StyleSheet, Text, View } from 'react-native';

import { api, useSession } from '../../features/auth/api';
import { createPartyApi } from '../../features/party/api';
import { READY_MINUTES } from '../../features/party/readiness';
import { createPoolApi } from '../../features/pool/api';
import { LoadFailure } from '../../features/pool/controls';
import { useLive } from '../../features/pool/session';
import { LABELS, OPTIONS, limitText } from '../../features/pool/state';
import { rideFlow } from '../../features/ride-request/api';
import {
  choiceOf, conditionsOf, forget, isSameRide, pendingOf, readParty, readPartyPlan, readSaved, readyNote, watchFlows, type Choice,
} from '../../features/ride-request/conditions';
import { confirmHref, partyRouteHref, PATHS, pickupZoneHref, type RideConditions, type RidePlan, type RideRoute } from '../../features/ride-request/handoff';
import { openParty, PartyStop, RestartRide } from '../../features/ride-request/restart';

const MODES: [RideConditions['mode'], string][] = [['PARTY_ONLY', '우리 일행끼리만 타기'], ['EXTERNAL_POOL', '다른 일행과 함께 타기']];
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
  const live = useLive(async () => {
    const before = flow.sent;
    const check = await readParty(party);
    // 진행 중인 호출이 있거나 접수된 호출이 이미 끝났으면 보낸 신청의 결과를 더 물을 것이 없다
    if (check.kind === 'CALL' || before?.kind === 'ACCEPTED') forget(flow, before);
    return check.kind === 'CALL' ? { check, saved: null } : { check, saved: readSaved(await pool.readPreferences()) };
  }, true);

  const goBack = () => (router.canGoBack() ? router.back() : router.replace(PATHS.route));
  const { check, saved } = live.seen?.value ?? {};
  if (!check || !saved) {
    return (
      <Screen title="같이 타기 설정" onBack={goBack}>
        <LoadFailure failure={live.failure} busy={live.busy} onRetry={live.load} />
        {check && check.kind !== 'READY' ? <PartyStop block={check} plan={plan} /> : null}
        {live.busy && !check ? <ActivityIndicator accessibilityLabel="일행과 동승 조건을 불러오는 중" /> : null}
      </Screen>
    );
  }
  const pending = pendingOf(flow);
  if (pending) {
    return (
      <Screen title="같이 타기 설정" onBack={goBack}>
        <Note title={flow.sent?.kind === 'SENDING' ? '앞에서 보낸 신청의 결과를 기다리고 있어요' : '앞에서 보낸 신청의 결과를 확인하지 못했어요'}>이미 접수됐을 수 있어요. 결과를 확인한 뒤에 새로 신청할 수 있어요.</Note>
        <Button title="신청 결과 확인하기" onPress={() => router.push(confirmHref(pending.plan, pending.conditions))} />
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
      title="같이 타기 설정" subtitle={`${plan.origin.name}에서 ${plan.destination.name}까지 · ${plan.pickupZone?.pickupZoneName ?? '승차장 정하지 않음'}`} onBack={goBack}
      footer={<Button title="일행 경로 확인하기" busy={live.busy} disabled={!conditions || isLocked} onPress={next} />}>
      <Section title="방식">
        {MODES.map(([value, label]) => <Check key={value} label={label} checked={mode === value} disabled={isLocked} onChange={() => setMode(value)} />)}
        {isPool ? (
          <Note title="다른 일행과 함께 타기는 아직 신청할 수 없어요">
            {`중형 택시를 같은 성별끼리 최대 ${saved.maxSize}명이 타는 방식이에요. 대표의 동승 동의를 저장할 방법이 아직 없어요. 우리 일행끼리만 타기를 골라 주세요.`}
          </Note>
        ) : null}
      </Section>
      <Rows items={[['우리 일행 (나 포함)', team ? `${team.acceptedIds.length}명` : check.kind === 'ALONE' ? '1명' : '확인 필요']]} />
      <Section title="차종">
        <Check label="중형" checked disabled={isLocked} onChange={() => {}} />
        <Check label="대형 (준비 중)" checked={false} disabled onChange={() => {}} />
      </Section>
      <Rows
        items={[
          ['다른 팀을 포함한 인원', isPool ? `최대 ${saved.maxSize}명` : team ? `우리 일행 ${team.acceptedIds.length}명만` : '우리 일행만'],
          ['성별', isPool ? '같은 성별끼리' : '상관없음'],
        ]}
      />
      {isMember ? (
        <Note title="조건은 대표가 정해요">경로를 보고 본인 확인을 할 수 있어요. 경로 만들기와 순서 변경, 신청은 대표만 할 수 있어요.</Note>
      ) : (
        <>
          <Section title="출발 가능 시각">
            {READY_MINUTES.map((value) => (
              <Check
                key={value} label={value ? `${value}분 뒤` : '지금'} checked={choice.readyInMinutes === value} disabled={isLocked}
                onChange={() => setPicked({ ...picked, readyInMinutes: value })}
              />
            ))}
            {team ? <Text style={styles.sub}>{readyNote(team.readyAt, choice.readyInMinutes)}</Text> : null}
          </Section>
          {LIMITS.map(([name, field]) => (
            <Section key={name} title={LABELS[field]}>
              {OPTIONS[field].map((value) => (
                <Check
                  key={value} label={limitText(field, value)} checked={choice[name] === value}
                  disabled={isLocked || (name === 'waitLimitMinutes' && value <= choice.readyInMinutes)} onChange={() => setPicked({ ...picked, [name]: value })}
                />
              ))}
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
        {team ? <Button kind="soft" title="일행 보기" onPress={() => openParty(router, plan)} /> : null}
      </Section>
    </Screen>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <View style={styles.section}>
      <Text accessibilityRole="header" style={styles.heading}>{title}</Text>
      {children}
    </View>
  );
}

const styles = StyleSheet.create({
  section: { gap: 8 },
  heading: { fontSize: 17, fontWeight: '700', color: color.ink },
  sub: { fontSize: 13, lineHeight: 19, color: color.sub },
});
