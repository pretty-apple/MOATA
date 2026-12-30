import { Button, Failure, Note, Rows, koreaTime, useTask } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useEffect, useRef, useState } from 'react';

import { api } from '../auth/api';
import { verifyArrival, type Arrival } from './actions';
import { createArrivalSender, needsRecheck } from './arrival-send';

const sender = createArrivalSender(randomUUID);

type Props = { session: number; callId: string; proposalId: string | null; recheck: () => void };
export function ArrivalPanel({ session, callId, proposalId, recheck }: Props) {
  const request = api.inSession(session);
  const path = '/customer/calls/' + encodeURIComponent(callId);
  const task = useTask();
  const [report, show] = useState<Arrival>();
  const [notice, tell] = useState('');
  const shown = useRef('');
  // 배정 상세가 없는 서버에서는 위에서 제안을 주지 않는다. 확인한 현황의 제안으로 배정을 구별한다.
  const assignment = JSON.stringify([session, callId, proposalId, report?.proposal_id]);
  useEffect(() => {
    shown.current = assignment;
    return () => void (shown.current = '');
  }, [assignment]);
  function check(send: boolean) {
    void task.run(async () => {
      tell('');
      try {
        const url = path + '/check-ins';
        const result = send && report
          ? await request<Arrival>('POST', url, { body: { proposal_id: report.proposal_id } })
          : await request<Arrival>('GET', url);
        show(verifyArrival(result, callId, send ? report?.proposal_id ?? proposalId : proposalId));
        if (send) tell('승차장 도착을 알렸어요. 탑승 확인은 별도예요.');
      } catch (e) {
        show(undefined);
        recheck();
        throw e;
      }
    });
  }
  function update(minutes: number | null) {
    void task.run(async () => {
      tell('');
      if (!report) return;
      const isSent = await sender.send({ request, session, callId, proposalId: report.proposal_id, minutes, now: api.clock.now, isCurrent: () => shown.current === assignment })
        .catch((e) => {
          if (needsRecheck(e)) {
            show(undefined);
            recheck();
          }
          throw e;
        });
      if (isSent) tell(minutes === null ? '일행에게 도착 예정 시각을 물었어요.' : '도착 예정 시각을 보냈어요. 승차 마감은 그대로예요.');
    });
  }
  return <>
    <Button title={report ? '도착 현황 새로고침' : '승차장 도착 · 일행 확인'} kind={report ? 'soft' : 'primary'} busy={task.busy} onPress={() => check(false)} />
    <Failure>{task.error}</Failure>
    {report && <>
      <Note title={'일행 ' + report.total_count + '명 중 ' + report.arrived_count + '명 도착'} />
      <Rows items={report.members.map((m, i) => ['일행 ' + (i + 1), m.arrived_at ? koreaTime(m.arrived_at) + ' 도착' : '도착 전', 'user'])} />
      <Button title="승차장에 도착했어요" busy={task.busy} onPress={() => check(true)} />
      <Button title="일행에게 도착 예정 시각 묻기" kind="soft" disabled={task.busy} onPress={() => update(null)} />
      {[3, 5].map(n => <Button key={n} kind="plain" title={n + '분 뒤 도착한다고 알리기'} disabled={task.busy} onPress={() => update(n)} />)}
      <Button title="접기" kind="plain" disabled={task.busy} onPress={() => show(undefined)} />
    </>}
    {notice ? <Note title={notice} /> : null}
  </>;
}
