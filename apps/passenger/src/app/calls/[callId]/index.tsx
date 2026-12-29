import { CallActions } from '../../../features/pickup/call-actions';
import { ApiError, Button, Failure, Note, Screen, useStream } from '@moata/shared';
import { Redirect, useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useReducer, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { api } from '../../../features/auth/api';
import { ProposalScreen } from '../../../features/pool/proposal';
import { BenefitsLink } from '../../../features/benefits/BenefitsLink';
import { stageOf } from '../../../features/entry/entry';
import { LoginFirst } from '../../../features/entry/login-first';

type Dispatch = { dispatch_status: string; proposal: { proposal_id: string } | null };

const CHECK_MS = 15_000;
const WAITING = {
  MATCHING: { title: '택시를 찾고 있어요', note: '배차가 정해지면 승차 안내를 열어요.' },
  PROPOSAL: { title: '동승 제안이 왔어요', note: '제안 정보를 확인하고 있어요.' },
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
  const [call, setCall] = useState<Dispatch | null>(null);
  const [error, setError] = useState('');
  const [asked, reload] = useReducer((count: number) => count + 1, 0);
  useFocusEffect(
    useCallback(() => {
      let ended = false;
      const timer = setInterval(reload, CHECK_MS);
      api.request<Dispatch>('GET', `/customer/calls/${encodeURIComponent(callId)}/dispatch`).then(
        (next) => {
          if (ended) return;
          if (stageOf(next.dispatch_status) === 'ENDED') clearInterval(timer);
          setCall(next);
          setError('');
        },
        (e) => {
          if (ended) return;
          if (e instanceof ApiError && [403, 404].includes(e.status)) setCall(null);
          setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.');
        },
      );
      return () => {
        ended = true;
        clearInterval(timer);
      };
    }, [callId, asked]),
  );
  useStream('customer', api, ({ type, scope_id }) => {
    if (type === 'auth.ok' || scope_id === callId) reload();
  });

  const stage = call && stageOf(call.dispatch_status);
  if (!error && stage === 'PROPOSAL' && call?.proposal?.proposal_id)
    return <ProposalScreen callId={callId} proposalId={call.proposal.proposal_id} onChange={reload} />;
  if (stage === 'PICKUP') return <Redirect href={{ pathname: '/calls/[callId]/pickup', params: { callId } }} />;
  return (
    <Screen title={stage ? WAITING[stage].title : '호출 확인'} onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}>
      {stage ? <Note title={WAITING[stage].note} /> : error ? null : <ActivityIndicator accessibilityLabel="불러오는 중" />}
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={reload} />
        </>
      ) : null}
      {stage && stage !== 'ENDED' && !error ? <CallActions callId={callId} onChange={reload} /> : null}
      {stage && stage !== 'ENDED' ? <BenefitsLink callId={callId} /> : null}
    </Screen>
  );
}
