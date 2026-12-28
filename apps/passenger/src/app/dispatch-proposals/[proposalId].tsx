import { Button, Failure, Note, Rows, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { ActivityIndicator } from 'react-native';

import type { Decision } from '../../features/pool/api';
import { LoadFailure } from '../../features/pool/controls';
import { PoolSession, acceptFor, pool, useLive, useNow, useReloadAt, useWrite } from '../../features/pool/session';
import {
  canRespond, dropoffText, isOngoing, minutesText, phaseOf, proposalDeadline, readConfirmed, routeId, savingText, timeText, won, type Entry, type Phase,
} from '../../features/pool/state';

const PHASE: Record<Phase, [string, string?]> = {
  mismatch: ['제안 내용이 바뀌었어요', '매칭 상태에서 최신 내용을 확인해 주세요.'],
  respond: ['함께 탈까요?', '두 일행이 모두 수락하면 기사님을 찾아요.'],
  member: ['대표가 답하기를 기다리고 있어요', '제안에는 일행의 대표만 답할 수 있어요.'],
  waiting: ['상대 일행의 답을 기다리고 있어요', '우리 일행은 수락했어요.'],
  overdue: ['답할 수 있는 시간이 지났어요', '제안이 끝났는지 확인하고 있어요.'],
  searching: ['기사님을 찾고 있어요', '두 일행이 모두 수락했어요. 아직 배차가 확정되지 않았어요.'],
  assigned: ['택시가 배정됐어요', '차량 번호를 확인하고 타세요.'],
  expired: ['답할 수 있는 시간이 지났어요'],
  declined: ['한쪽이 거절해 함께 타지 않아요'],
  canceled: ['호출이 취소돼 제안이 끝났어요'],
  closed: ['끝난 제안이에요'],
  ended: ['끝난 호출이에요'],
  checking: ['배차 상태를 확인하고 있어요', '아직 배차가 확정되지 않았어요.'],
};
const DONE: Phase[] = ['mismatch', 'expired', 'declined', 'canceled', 'closed', 'ended'];

export default function ProposalScreen() {
  const params = useLocalSearchParams<{ proposalId?: string | string[]; callId?: string | string[] }>();
  const router = useRouter();
  const [callId, proposalId] = [routeId(params.callId), routeId(params.proposalId)];
  return (
    <PoolSession id={JSON.stringify([params.proposalId, params.callId])}>
      {callId && proposalId ? (
        <ProposalStatus entry={{ callId, proposalId }} />
      ) : (
        <Screen title="동승 제안" onBack={() => router.replace('/')}>
          <Note title="어느 호출의 제안인지 알 수 없어요">매칭 상태 화면에서 제안을 다시 열어 주세요.</Note>
        </Screen>
      )}
    </PoolSession>
  );
}

function ProposalStatus({ entry }: { entry: Entry }) {
  const { callId, proposalId } = entry;
  const router = useRouter();
  const now = useNow();
  // 조회에 실패하면 앞의 제안을 버린다. 끝난 제안인지는 알 수 없으므로 실패만 알린다
  const { seen, failure, busy, isReady, load, current, drop } = useLive(
    (turn) => readConfirmed(() => Promise.all([pool.readProposal(proposalId), pool.readDispatch(callId)]), entry, acceptFor(callId), turn),
    true,
  );
  const answering = useWrite(load, drop);
  useReloadAt(seen && proposalDeadline(seen.value), now, load);

  const phase = seen ? phaseOf(seen.value, entry, now) : null;

  const answer = (decision: Decision) => {
    const fresh = current();
    if (!fresh) return;
    const { proposal, dispatch, isMatched } = fresh.value;
    if (!isMatched || !canRespond(entry, proposal, dispatch, Date.now())) return void load();
    void answering.write([proposal.version, decision], (key) => pool.respond(proposalId, proposal.version, decision, key));
  };
  const toMatching = () => router.dismissTo({ pathname: '/calls/[callId]/matching', params: { callId } });

  const proposal = seen?.value.isMatched ? seen.value.proposal : null;
  const trip = phase === 'assigned' ? seen?.value.dispatch.trip : null;

  return (
    <Screen
      title="동승 제안" onBack={() => (router.canGoBack() ? router.back() : toMatching())}
      footer={
        phase === 'respond' ? (
          <>
            <Button title="함께 탈게요" busy={answering.busy} disabled={!isReady} onPress={() => answer('ACCEPTED')} />
            <Button kind="soft" title="거절할게요" disabled={answering.busy || !isReady} onPress={() => answer('DECLINED')} />
          </>
        ) : failure || (phase && DONE.includes(phase)) ? (
          <Button kind="soft" title="매칭 상태 보기" onPress={toMatching} />
        ) : null
      }>
      <LoadFailure failure={failure} busy={busy} onRetry={load} />
      {phase ? <Note title={PHASE[phase][0]}>{PHASE[phase][1]}</Note> : busy ? <ActivityIndicator accessibilityLabel="불러오는 중" /> : null}
      {phase === 'mismatch' ? <Button kind="soft" title="다시 불러오기" busy={busy} onPress={load} /> : null}
      {seen && isOngoing(seen.value, entry) ? <Button kind="soft" title="새로고침" busy={busy} onPress={load} /> : null}
      {trip ? (
        <Rows
          items={[
            ['차량 번호', trip.vehicle.plate_number],
            ['차량', [trip.vehicle.color, trip.vehicle.model].filter(Boolean).join(' · ') || '정보 없음'],
            ['기사님', trip.driver.name],
          ]}
        />
      ) : null}
      {proposal ? (
        <Rows
          items={[
            ...(phase === 'respond'
              ? [['답할 수 있는 시간', `${Math.max(0, Math.ceil((Date.parse(proposal.expires_at) - now) / 1000))}초`] as [string, string]]
              : []),
            ['타는 곳', proposal.entrance ?? '확인 중'],
            ['타는 시각', timeText(proposal.pickup_at)],
            ['함께 타는 상대 인원', `${proposal.companion_count}명`],
            ['내 일행 예상 요금', won(proposal.pooled_fare_est)],
            ['따로 탈 때보다 절약', savingText(proposal.solo_fare_est, proposal.pooled_fare_est)],
            ['내 일행 요금 상한', proposal.fare_cap === null ? '정해지지 않음' : won(proposal.fare_cap)],
            ['내 일행 하차 순서', dropoffText(proposal.stops)],
            ['돌아가는 시간', minutesText(proposal.detour_seconds)],
            ['기다리는 시간', minutesText(proposal.wait_seconds)],
          ]}
        />
      ) : null}
      <Failure>{answering.error}</Failure>
    </Screen>
  );
}
