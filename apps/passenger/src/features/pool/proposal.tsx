import { Button, Failure, Note, Rows, Screen } from '@moata/shared';
import { useEffect, useRef, useSyncExternalStore } from 'react';
import { ActivityIndicator } from 'react-native';

import type { Decision } from './api';
import { LoadFailure } from './controls';
import { CallSession, acceptFor, pool, useLive, useNow, useRecheck, useReloadAt, useTop } from './session';
import {
  checkAnswer, dropoffText, fareLine, isOngoing, latestConfirmed, minutesText, phaseOf, proposalDeadline, readBoth, readConfirmed, readFare, routeId, savingText,
  timeText, won, type Entry, type FareRead, type Phase, type ProposalWrite,
} from './state';

const PHASE: Record<Phase, [string, string?]> = {
  mismatch: ['제안 내용이 바뀌었어요', '다시 불러와 최신 내용을 확인해 주세요.'],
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
const DONE: Phase[] = ['expired', 'declined', 'canceled', 'closed', 'ended'];

type Props = Entry & { onChange: () => Promise<void>; writer: ProposalWrite };

export function ProposalScreen({ callId, proposalId, onChange, writer }: Props) {
  return (
    <CallSession id={JSON.stringify([callId, proposalId])}>
      {routeId(callId) && routeId(proposalId) ? (
        <ProposalStatus callId={callId} proposalId={proposalId} onChange={onChange} writer={writer} />
      ) : (
        <Screen title="동승 제안">
          <Note title="어느 호출의 제안인지 알 수 없어요">호출 화면에서 다시 열어 주세요.</Note>
        </Screen>
      )}
    </CallSession>
  );
}

function ProposalStatus({ callId, proposalId, onChange, writer }: Props) {
  const entry: Entry = { callId, proposalId };
  const now = useNow();
  // 조회에 실패하면 앞의 제안을 버린다. 끝난 제안인지는 알 수 없으므로 실패만 알린다
  const live = useLive((turn) => {
    const accept = acceptFor(callId); // 답이 늦게 와도 조회를 시작한 로그인의 번호로 기억한다
    return readConfirmed(() => readBoth(accept, pool.readProposal(proposalId), pool.readDispatch(callId)), entry, accept, turn);
  }, true);
  const { seen, failure, busy, isReady, load, current, drop } = live;
  const { notify, refresh } = useRecheck(onChange, live);
  const answering = useSyncExternalStore(writer.subscribe, writer.get);
  const reads = useRef({ load, drop });
  reads.current = { load, drop };
  useEffect(() => writer.bind({ reload: () => reads.current.load(), drop: () => reads.current.drop() }), [writer]);
  // 화면에는 이 값만 쓴다. 답할 때는 checkAnswer가 조회한 자료 그대로인지 보므로 seen을 넘긴다
  const top = useTop(callId);
  const value = seen && latestConfirmed(seen.value, top);
  useReloadAt(value && proposalDeadline(value), now, callId, live, notify);

  // 예상 분담금은 따로 조회해 실패해도 제안과 답을 막지 않는다. 제안을 새로 받을 때마다 다시 조회하고, 제안이 아직 없으면 요청하지 않는다
  // 견적을 확인하려고 다시 읽은 제안은 견주기만 하고 번호를 기억하지 않는다. 답하는 동안에는 곧 바뀔 제안이라 견적을 쓰지 않고, 답이 끝난 뒤에 조회한다
  const fare = useLive<FareRead | null>((turn) => {
    const accept = acceptFor(callId);
    const usable = () => (writer.get().busy ? null : current());
    const pair = () => Promise.all([pool.readProposal(proposalId), pool.readDispatch(callId)]);
    return readFare(entry, { fare: () => pool.readFareEstimates(proposalId), pair }, usable, accept, turn);
  });
  useEffect(() => {
    if (isReady && !answering.busy) void fare.load();
  }, [seen, answering.busy]);
  const myFare = fareLine(entry, seen, top, fare.isReady && fare.seen ? fare.seen.value : null, isReady && !answering.busy, now);

  const phase = value ? phaseOf(value, entry, now) : null;

  const answer = (decision: Decision) => {
    const check = checkAnswer(entry, seen, current(), acceptFor(callId), Date.now());
    if (check === 'reload') void refresh();
    if (check !== 'send' || !seen) return;
    const { version } = seen.value.proposal;
    void writer.write([version, decision], (key) => pool.respond(proposalId, version, decision, key), onChange);
  };

  const proposal = value?.isMatched ? value.proposal : null;
  const trip = phase === 'assigned' ? value?.dispatch.trip : null;

  return (
    <Screen
      title="동승 제안"
      footer={
        phase === 'respond' ? (
          <>
            <Button title="함께 탈게요" busy={answering.busy} disabled={!isReady} onPress={() => answer('ACCEPTED')} />
            <Button kind="soft" title="거절할게요" disabled={answering.busy || !isReady} onPress={() => answer('DECLINED')} />
          </>
        ) : failure || (phase && DONE.includes(phase)) ? (
          <Button kind="soft" title="매칭 상태 보기" busy={busy} onPress={refresh} />
        ) : null
      }>
      <LoadFailure failure={failure} busy={busy} onRetry={refresh} />
      {phase ? <Note title={PHASE[phase][0]}>{PHASE[phase][1]}</Note> : busy ? <ActivityIndicator accessibilityLabel="불러오는 중" /> : null}
      {value && (phase === 'mismatch' || isOngoing(value, entry)) ? (
        <Button kind="soft" title={phase === 'mismatch' ? '다시 불러오기' : '새로고침'} busy={busy} onPress={refresh} />
      ) : null}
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
            ...(myFare === null || myFare === 'failed' ? [] : [['내 예상 분담금', myFare === 'loading' ? '확인 중' : won(myFare)] as [string, string]]),
            ['따로 탈 때보다 절약', savingText(proposal.solo_fare_est, proposal.pooled_fare_est)],
            ['내 일행 요금 상한', proposal.fare_cap === null ? '정해지지 않음' : won(proposal.fare_cap)],
            ['내 일행 하차 순서', dropoffText(proposal.stops)],
            ['돌아가는 시간', minutesText(proposal.detour_seconds)],
            ['기다리는 시간', minutesText(proposal.wait_seconds)],
          ]}
        />
      ) : null}
      <Failure>{myFare === 'failed' ? '예상 요금을 확인할 수 없어요.' : ''}</Failure>
      <Failure>{answering.error}</Failure>
    </Screen>
  );
}
