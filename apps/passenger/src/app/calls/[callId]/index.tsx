import { Button, Failure, Note, color, useStream } from '@moata/shared';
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
import { EndedCall } from '../../../features/ride-request/ended-call';
import { endingOf, isClosing } from '../../../features/ride-request/ending';
import { koreanTime } from '../../../features/ride-request/format';
import { RouteMap } from '../../../features/ride-request/route-map';
import { MapPage } from '../../../features/riding/parts';

const CHECK_MS = 15_000;
const WAITING = {
  MATCHING: { title: '택시를 찾고 있어요', note: '승차장은 택시가 정해지면 알려 드려요.' },
  PROPOSAL: { title: '동승 제안이 왔어요', note: '제안 동의 화면을 준비하고 있어요.' },
  CLOSING: { title: '택시를 찾지 못했어요', note: '기다리는 시간이 끝나 호출을 정리하고 있어요. 잠시만 기다려 주세요.' },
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
  const isLeftOpen = !!seen && seen.value.mode !== 'EXTERNAL_POOL' && isClosing(seen.value.dispatch);
  const isEnded = seen?.value.dispatch.dispatch_status === 'ENDED' && !isLeftOpen;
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
  const callActions = dispatch && !failure && !isBehind(dispatch, top) && !isEnded ? (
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
  const call = seen?.value.detail;
  const { origin, destination } = call ?? {};
  const map = origin && destination ? (height: number) => <RouteMap origin={origin} destination={destination} height={height} /> : null;
  if (view.type === 'WAITING' && view.stage === 'ENDED' && !isLeftOpen && call)
    return (
      <MapPage title={endingOf(call.status, call.end_reason).title} map={map} onBack={goBack}>
        <EndedCall call={call} />
        {retry}
      </MapPage>
    );
  const stage = view.type !== 'WAITING' ? null : view.stage === 'ENDED' ? 'CLOSING' : view.stage;
  const limit = stage === 'MATCHING' ? call?.wait_limit_at : null;
  const until = limit && Date.parse(limit) > (api.clock.now() ?? Date.now()) ? `${koreanTime(limit)}까지 찾아요.` : undefined;
  return (
    <MapPage title={stage ? WAITING[stage].title : '호출 확인'} map={map} onBack={goBack}>
      {stage ? <Note title={WAITING[stage].note}>{until}</Note> : failure ? null : <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />}
      {retry}
      {stage ? callActions : null}
      {stage && stage !== 'CLOSING' ? <BenefitsLink callId={callId} /> : null}
    </MapPage>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1, backgroundColor: color.white },
  line: { flexDirection: 'row', justifyContent: 'center', gap: 8 },
  wide: { flex: 1 },
  actions: { width: '100%', maxWidth: 480, alignSelf: 'center', paddingHorizontal: 20, paddingTop: 12, gap: 8, borderTopWidth: 1, borderTopColor: color.line },
});
