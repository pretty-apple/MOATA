import { ApiError, Button, Check, Done, Failure, Field, LinkRow, Note, Pair, useTask } from '@moata/shared';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';

import { api } from '../auth/api';
import { SafeCall } from './safe-call';

type Status = 'WAITING' | 'CHECKED_IN' | 'PIN_VERIFIED' | 'RECHECK' | 'BOARDED' | 'ALIGHTED' | 'NO_SHOW';
type Boarding = { passengers: { participant_id: string; status: Status }[]; is_pin_checked: boolean; is_representative_change_required: boolean };
type Result = { passengers: { participant_id: string; status: Status }[]; is_pin_checked?: boolean; is_representative_change_required?: boolean };
const DONE: Partial<Record<Status, string>> = { BOARDED: '탔어요', ALIGHTED: '내렸어요', NO_SHOW: '안 탔어요' };

export function Passengers({ callId, tripId, participantIds }: { callId: string; tripId: string; participantIds: string[] }) {
  const [status, setStatus] = useState<Record<string, Status>>({});
  const [chosen, setChosen] = useState<string[]>([]);
  const [pin, setPin] = useState('');
  const [pinChecked, setPinChecked] = useState(false);
  const [contacted, setContacted] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [needsRepresentative, setNeedsRepresentative] = useState(false);
  const { busy, error, run } = useTask();

  const refresh = async () => {
    const now = await api.request<Boarding>('GET', `/driver/calls/${callId}/boarding`);
    setStatus(Object.fromEntries(now.passengers.map((p) => [p.participant_id, p.status])));
    setPinChecked(now.is_pin_checked);
    setNeedsRepresentative(now.is_representative_change_required);
    setChosen([]);
    setConfirming(false);
  };
  useFocusEffect(useCallback(() => void run(refresh), [callId]));

  const send = (path: 'boarding' | 'no-show', extra: object) =>
    run(async () => {
      const body = { trip_id: tripId, participant_ids: chosen, ...extra };
      const result = await api.request<Result>('POST', `/driver/calls/${callId}/${path}`, { body }).catch(async (e) => {
        if (e instanceof ApiError && e.code === 'PASSENGER_ALREADY_PROCESSED') await refresh();
        throw e;
      });
      setStatus((old) => ({ ...old, ...Object.fromEntries(result.passengers.map((p) => [p.participant_id, p.status])) }));
      if (result.is_pin_checked) setPinChecked(true);
      if (result.is_representative_change_required !== undefined) setNeedsRepresentative(result.is_representative_change_required);
      setChosen([]);
      setContacted(false);
      setConfirming(false);
    });

  return (
    <>
      {participantIds.map((id, i) => {
        const done = DONE[status[id]];
        return done ? (
          <LinkRow key={id} icon={status[id] === 'NO_SHOW' ? 'absent' : 'checked'} title={`승객 ${i + 1}`} right={status[id] === 'NO_SHOW' ? done : <Done text={done} />} />
        ) : (
          <Check
            key={id} label={`승객 ${i + 1}`} checked={chosen.includes(id)}
            onChange={(on) => {
              setConfirming(false);
              setChosen((old) => (on ? [...old, id] : old.filter((other) => other !== id)));
            }}
          />
        );
      })}
      {needsRepresentative ? <Note tone="bad" title="대표가 타지 않았어요">일행이 새 대표를 정해야 출발할 수 있어요.</Note> : null}
      {participantIds.every((id) => DONE[status[id]]) ? null : (
        <>
          {pinChecked ? null : (
            <Field
              label="일행 PIN 4자리" value={pin} onChangeText={(text) => setPin(text.replace(/[^0-9]/g, ''))}
              keyboardType="number-pad" maxLength={4} hint="승객 화면에 보이는 번호를 물어보세요." ok
            />
          )}
          <Button
            title="고른 승객 탑승 확인" busy={busy} disabled={!chosen.length || (!pinChecked && pin.length !== 4)}
            onPress={() => send('boarding', { pin: pinChecked ? null : pin })}
          />
          <SafeCall callId={callId} tripId={tripId} />
          <Check label="승객에게 연락해 봤어요" checked={contacted} onChange={setContacted} />
          {confirming ? (
            <>
              <Note tone="bad" title={`승객 ${participantIds.flatMap((id, i) => (chosen.includes(id) ? [i + 1] : [])).join(', ')}번을 안 탄 것으로 처리할까요?`}>한 번 처리하면 되돌릴 수 없어요.</Note>
              <Pair left={<Button kind="outline" title="취소" disabled={busy} onPress={() => setConfirming(false)} />}>
                <Button title="네, 안 탔어요" busy={busy} disabled={!chosen.length} onPress={() => send('no-show', { is_contact_attempted: contacted })} />
              </Pair>
            </>
          ) : (
            <Button kind="outline" title="고른 승객 미탑승 처리" disabled={busy || !chosen.length} onPress={() => setConfirming(true)} />
          )}
          <Failure>{error}</Failure>
          {error && !Object.keys(status).length ? <Button kind="soft" title="다시 불러오기" onPress={() => run(refresh)} /> : null}
        </>
      )}
    </>
  );
}
