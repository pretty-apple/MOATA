import { Button, Failure, Note, Rows, koreaTime, useIdempotencyKey, useSecondsLeft, useTask } from '@moata/shared';
import { useState } from 'react';
import { View } from 'react-native';

import { api } from '../auth/api';
import { createPoolApi, type Decision } from '../pool/api';
import { available, stale, type Alternative, type Changes } from './actions';

export function Alternatives({ callId, session, recheck }: { callId: string; session: number; recheck: () => void }) {
  const request = api.inSession(session);
  const [changes, show] = useState<Changes>();
  const [notice, setNotice] = useState('');
  const task = useTask();
  const keyFor = useIdempotencyKey();
  const load = () => task.run(async () => {
    setNotice('');
    show(undefined);
    const data = await request<Changes>('GET', '/customer/calls/' + encodeURIComponent(callId) + '/pickup-alternatives');
    if (data.call_id !== callId) stale();
    if (!data.current?.name || !Array.isArray(data.alternatives) || data.alternatives.some(a =>
      !a.pickup?.name || !a.proposal_id || !Number.isInteger(a.version) || !Number.isFinite(Date.parse(a.pickup_at)) ||
      ![a.walk_seconds, a.wait_seconds, a.party_fare_estimate_krw, a.party_fare_cap_krw].every(Number.isFinite))) {
      setNotice('비교할 승차장 정보가 아직 없어요. 새 지점이 확정될 때까지 기다려 주세요.');
      return;
    }
    show(data);
  });
  function respond(item: Alternative, decision: Decision) {
    void task.run(async () => {
      const { proposal_id: id, version, respond_by } = item;
      const valid = () => !!respond_by && available(respond_by, api.clock.now());
      try {
        if (!item.is_consent_required || !valid()) stale();
        const pool = createPoolApi({ request });
        const proposal = await pool.readProposal(id);
        if (!valid() || proposal.call_id !== callId || proposal.proposal_id !== id || proposal.version !== version ||
            !proposal.is_representative || !proposal.is_response_required || proposal.decision != null) stale();
        await createPoolApi({ request: (method, path, opts) => request(method, path, { ...opts, canResend: valid }) })
          .respond(id, version, decision, keyFor([id, version, decision]));
        setNotice('응답을 보냈어요. 새 승차장이 확정될 때까지 기다려 주세요.');
      } finally {
        show(undefined);
        recheck();
      }
    });
  }
  return <>
    <Button kind="soft" title="대체 승차장 확인" busy={task.busy} onPress={load} />
    <Failure>{task.error}</Failure>
    {notice ? <Note title={notice} /> : null}
    {changes && <>
      <Note title={'기존 승차장 · ' + changes.current.name}>
        {changes.alternatives.length ? '새 지점 확정 전에는 이동하지 마세요.' : '대안이 없어요. 재배차나 무료 취소가 가능한지 확인해 주세요.'}
      </Note>
      {changes.alternatives.map(item => <Option key={item.proposal_id} item={item} busy={task.busy} respond={respond} />)}
    </>}
  </>;
}

function Option({ item, busy, respond }: { item: Alternative; busy: boolean; respond: (item: Alternative, decision: Decision) => void }) {
  const seconds = useSecondsLeft(api.clock, item.respond_by);
  const disabled = busy || !seconds;
  return <View style={{ gap: 12 }}>
    <Rows items={[
      ['대안', item.pickup.name + ' · ' + item.pickup.bay_name],
      ['승차 시각', koreaTime(item.pickup_at)],
      ['도보 · 대기', Math.ceil(item.walk_seconds / 60) + '분 · ' + Math.ceil(item.wait_seconds / 60) + '분'],
      ['예상 요금', item.party_fare_estimate_krw.toLocaleString('ko-KR') + '원'],
      ['요금 상한', item.party_fare_cap_krw.toLocaleString('ko-KR') + '원'],
    ]} />
    {item.is_consent_required ? <>
      <Note title="대표 동의가 필요해요">{seconds ? seconds + '초 남음' : '응답 가능 시간을 다시 확인해 주세요.'}</Note>
      <Button title="변경 동의" disabled={disabled} onPress={() => respond(item, 'ACCEPTED')} />
      <Button kind="plain" title="변경 거절" disabled={disabled} onPress={() => respond(item, 'DECLINED')} />
    </> : <Note title="추가 동의 없이 처리돼요" />}
  </View>;
}
