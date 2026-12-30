import { Button, Failure, Note, Screen, color, useStream } from '@moata/shared';
import { Redirect, useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useEffect } from 'react';
import { ActivityIndicator, ScrollView, StyleSheet, View, useWindowDimensions } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { api } from '../../../features/auth/api';
import { BenefitsLink } from '../../../features/benefits/BenefitsLink';
import { LoginFirst } from '../../../features/entry/login-first';
import { CallActions } from '../../../features/pickup/call-actions';
import { readEntry, viewOf, type CallDetail } from '../../../features/pool/entry';
import { MatchingScreen } from '../../../features/pool/matching';
import { ProposalScreen } from '../../../features/pool/proposal';
import { acceptFor, pool, useConversion, useLive, useProposalWrites, useTop } from '../../../features/pool/session';
import { isBehind } from '../../../features/pool/state';

const CHECK_MS = 15_000;
const WAITING = {
  MATCHING: { title: '택시를 찾고 있어요', note: '매칭 화면을 준비하고 있어요.' },
  PROPOSAL: { title: '동승 제안이 왔어요', note: '제안 동의 화면을 준비하고 있어요.' },
  ENDED: { title: '끝난 호출이에요', note: '이 호출은 더 진행되지 않아요.' },
};

export default function CallEntry() {
  const { callId } = useLocalSearchParams<{ callId: string }>();
  return (
    <LoginFirst type="CALL" id={callId}>
      <CallStage key={callId} callId={callId} />
    </LoginFirst>
  );
}

function CallStage({ callId }: { callId: string }) {
  const router = useRouter();
  const { height } = useWindowDimensions();
  const top = useTop(callId);
  const proposalWrites = useProposalWrites();
  const { seen, failure, load, isActive, isLoading } = useLive((turn) =>
    readEntry(
      { dispatch: () => pool.readDispatch(callId), detail: () => api.request<CallDetail>('GET', `/customer/calls/${encodeURIComponent(callId)}`) },
      acceptFor(callId), // 답이 늦게 와도 조회를 시작한 로그인의 번호로 기억한다
      turn,
    ),
  );
  const reload = () => void load();
  // 새 호출의 내용은 응답으로 그리지 않고 그 호출의 화면이 처음부터 조회한다
  const conversion = useConversion(callId, {
    isActive,
    onChange: reload,
    onConverted: (next) => router.replace({ pathname: '/calls/[callId]', params: { callId: next } }),
  });
  const isEnded = seen?.value.dispatch.dispatch_status === 'ENDED';
  useFocusEffect(
    useCallback(() => {
      if (isEnded) return;
      const timer = setInterval(() => {
        if (!isLoading()) reload();
      }, CHECK_MS);
      return () => clearInterval(timer);
    }, [isEnded]),
  );
  useStream('customer', api, ({ type, scope_id }) => {
    if (type === 'auth.ok' || scope_id === callId) reload();
  });
  // 매칭이나 제안 화면이 더 높은 번호를 먼저 보면 어느 화면을 보일지 다시 정한다
  useEffect(() => {
    if (seen && isBehind(seen.value.dispatch, top) && !isLoading()) reload();
  }, [top]);

  const goBack = () => (router.canGoBack() ? router.back() : router.replace('/'));
  const retry = failure ? (
    <>
      <Failure>{failure.message}</Failure>
      <Button kind="soft" title="다시 불러오기" onPress={reload} />
    </>
  ) : null;
  const view = viewOf(seen?.value ?? null, top);
  const dispatch = seen?.value.dispatch;
  const callActions = dispatch && !failure && !isBehind(dispatch, top) && dispatch.dispatch_status !== 'ENDED' ? (
    <CallActions key={dispatch.state_version} callId={callId} unassignedVersion={dispatch.state_version}
      onChange={reload} canNavigate={isActive} />
  ) : null;
  if (view.type === 'PICKUP') return <Redirect href={{ pathname: '/calls/[callId]/pickup', params: { callId } }} />;
  if (view.type === 'MATCHING' || view.type === 'PROPOSAL')
    return (
      <View style={styles.fill}>
        {view.type === 'PROPOSAL' ? (
          <ProposalScreen
            key={view.key} callId={callId} proposalId={view.proposalId} onChange={load} writer={proposalWrites(view.proposalId)} />
        ) : (
          <MatchingScreen key={view.key} callId={callId} onChange={reload} conversion={conversion} />
        )}
        <SafeAreaView edges={['bottom']} style={styles.actions}>
          {retry}
          {view.type === 'MATCHING' && callActions ? (
            <ScrollView keyboardShouldPersistTaps="handled" style={{ maxHeight: height * 0.35 }}>
              {callActions}
            </ScrollView>
          ) : null}
          <View style={styles.line}>
            {view.type === 'MATCHING' && view.isEnded ? null : <View style={styles.wide}><BenefitsLink callId={callId} /></View>}
            <Button kind="plain" title="뒤로" onPress={goBack} />
          </View>
        </SafeAreaView>
      </View>
    );
  const stage = view.type === 'WAITING' ? view.stage : null;
  return (
    <Screen title={stage ? WAITING[stage].title : '호출 확인'} onBack={goBack}>
      {stage ? <Note title={WAITING[stage].note} /> : failure ? null : <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />}
      {retry}
      {stage && stage !== 'ENDED' ? callActions : null}
      {stage && stage !== 'ENDED' ? <BenefitsLink callId={callId} /> : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1, backgroundColor: color.white },
  line: { flexDirection: 'row', justifyContent: 'center', gap: 8 },
  wide: { flex: 1 },
  actions: { width: '100%', maxWidth: 480, alignSelf: 'center', paddingHorizontal: 20, paddingTop: 12, gap: 8, borderTopWidth: 1, borderTopColor: color.line },
});
