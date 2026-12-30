import { ApiError, Button, Check, Failure, Note, Rows, koreaTime, useIdempotencyKey, useSecondsLeft, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api, useSession } from '../auth/api';
import { detailPath } from '../call-recovery/recovery';
import { available, cancellation, decisions, reasons, recoveryBody, stale, type Decision, type Estimate, type Recovery, type Snapshot } from './actions';

const money = (n: number | null) => n == null ? '확인 중' : n.toLocaleString('ko-KR') + '원';
type Panel = { call: Snapshot; estimate: Estimate } | Recovery;
type CancelEstimate = Estimate & Pick<Snapshot, 'call_id' | 'state_version' | 'trip_id'>;
type Props = { callId: string; tripId?: string; unassignedVersion?: number; onChange?: () => void; canNavigate?: () => boolean };

export function CallActions(props: Props) {
  const { session, tokens } = useSession();
  const path = detailPath(props.callId);
  return tokens && path ? <Actions {...props} key={JSON.stringify([session, path, props.tripId])} session={session} path={path} /> : null;
}

function Actions({ callId, tripId, unassignedVersion, path, session, onChange, canNavigate }: Props & { session: number; path: string }) {
  const router = useRouter();
  const request = api.inSession(session);
  const task = useTask();
  const key = useIdempotencyKey();
  const [panel, show] = useState<Panel>();
  const [reason, select] = useState<keyof typeof reasons>();
  const [choice, choose] = useState<Decision>();
  const [notice, tell] = useState('');
  const recovery = panel && 'options' in panel ? panel : null;
  const left = useSecondsLeft(api.clock, recovery?.decide_by);

  const dismissCanceled = () => {
    if (canNavigate?.() !== false) router.dismissTo('/');
  };

  function load(kind: 'cancel' | 'recover') {
    void task.run(async () => {
      show(undefined);
      choose(undefined);
      select(undefined);
      tell('');
      if (kind === 'recover') {
        const options = await request<Recovery>('GET', path + '/recovery-options');
        if (options.call_id !== callId || !Array.isArray(options.options)) stale();
        if (!options.options.some(d => Object.hasOwn(decisions, d))) return tell('지금 선택할 수 있는 복구 방법이 없어요.');
        show(options);
        return;
      }
      const [call, estimate] = await Promise.all([
        request<Snapshot>('GET', path), request<CancelEstimate>('GET', path + '/cancellation-estimate'),
      ]);
      if (call.call_id !== callId || call.trip_id !== (tripId ?? null)) stale();
      if (unassignedVersion !== undefined && (
        call.state_version !== unassignedVersion || estimate.state_version !== unassignedVersion ||
        estimate.call_id !== callId || estimate.trip_id !== null
      )) {
        onChange?.();
        stale();
      }
      if (!estimate.can_cancel) return tell('지금은 취소할 수 없어요.');
      cancellation(call, tripId ?? null, estimate, 'ETC');
      show({ call, estimate });
    });
  }

  function confirm() {
    if (!panel) return;
    void task.run(async () => {
      try {
        if ('estimate' in panel && reason) {
          const body = cancellation(panel.call, tripId ?? null, panel.estimate, reason);
          const url = path + '/cancellations';
          const result = await request<{ call_id: string; call_status: string }>('POST', url, { body, idempotencyKey: key([url, body]) });
          if (result.call_id !== callId || result.call_status !== 'CANCELED') stale();
          return dismissCanceled();
        }
        if (recovery && choice) {
          const body = recoveryBody(recovery, choice, api.clock.now());
          const url = path + '/recovery-decisions';
          const result = await request<{ call_id: string; decision: Decision; call_status: string }>('POST', url, {
            body, idempotencyKey: key([url, body]), canResend: () => available(recovery.decide_by, api.clock.now()),
          });
          if (result.call_id !== callId || result.decision !== choice) stale();
          if (result.call_status === 'CANCELED') return dismissCanceled();
          tell(choice === 'DEPART_WITH_REMAINING' ? '출발에 동의했어요. 기사님의 출발 처리를 기다려 주세요.' : '선택을 저장했어요.');
          onChange?.();
        }
      } catch (e) {
        if (e instanceof ApiError && e.code === 'RESERVATION_CANCELLATION_REQUIRED')
          return tell('시간 예약은 예약 내역에서 취소해 주세요.');
        if (e instanceof ApiError && [403, 409, 410].includes(e.status)) onChange?.();
        throw e;
      } finally {
        show(undefined);
      }
    });
  }

  return <>
    <Failure>{task.error}</Failure>
    {notice ? <Note title={notice} /> : null}
    {!panel && <>
      {unassignedVersion === undefined ?
        <Button kind="soft" busy={task.busy} title="동승 일행 변경 · 재배차 확인" onPress={() => load('recover')} /> : null}
      <Button kind="plain" busy={task.busy} title="취소 비용 확인" onPress={() => load('cancel')} />
    </>}
    {panel && 'estimate' in panel && <>
      <Rows items={[
        ['예상 취소 수수료', money(panel.estimate.fee_krw)],
        ['오늘 취소', Number.isInteger(panel.estimate.today_cancel_count) ? panel.estimate.today_cancel_count + '회' : '확인 중'],
        ['이용 제한', panel.estimate.will_be_restricted == null ? '확인 중' : panel.estimate.will_be_restricted ? (panel.estimate.restricted_until ? new Date(panel.estimate.restricted_until).toLocaleString('ko-KR') + '까지' : '제한 예정') : '없음'],
      ]} />
      {(Object.keys(reasons) as (keyof typeof reasons)[]).map(r => <Check key={r} label={reasons[r]} checked={r === reason} disabled={task.busy} onChange={() => select(r)} />)}
      <Button title={money(panel.estimate.fee_krw) + ' 확인 후 호출 취소'} busy={task.busy} disabled={!reason} onPress={confirm} />
    </>}
    {recovery && <>
      <Note title={recovery.situation === 'DRIVER_CANCELED' ? '기사님이 취소해 다시 찾고 있어요'
        : recovery.situation === 'PICKUP_CHANGE_FAILED' ? '통제된 승차장을 바꾸지 못했어요. 무료로 취소할 수 있어요' : '남은 일행의 탑승 방법을 선택해 주세요'}>
        {recovery.decide_by ? koreaTime(recovery.decide_by) + '까지 · ' + (left ?? 0) + '초 남음' : '현재 가능한 선택지만 표시해요.'}
      </Note>
      <Rows items={[['남은 인원', recovery.remaining_passenger_count + '명'], ['예상 요금', money(recovery.party_fare_estimate_krw)], ['요금 상한', money(recovery.party_fare_cap_krw)]]} />
      {recovery.options.filter(d => Object.hasOwn(decisions, d)).map(d =>
        <Check key={d} label={decisions[d]} checked={choice === d} disabled={task.busy} onChange={() => choose(d)} />)}
      <Button title={choice ? decisions[choice] + ' 확정' : '선택 확인'} busy={task.busy} disabled={!choice || !available(recovery.decide_by, api.clock.now())} onPress={confirm} />
    </>}
    {panel && <Button kind="plain" title="돌아가기" disabled={task.busy} onPress={() => show(undefined)} />}
  </>;
}
