import { Failure, LinkRow, Note, useIdempotencyKey, useTask } from '@moata/shared';
import { useState } from 'react';
import { Linking } from 'react-native';

import { api } from '../auth/api';

export function SafeCall({ callId, tripId }: { callId: string; tripId: string }) {
  const [number, setNumber] = useState('');
  const [round, setRound] = useState(0);
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();

  const call = () =>
    run(async () => {
      const body = { trip_id: tripId };
      const { safe_number } = await api.request<{ safe_number: string }>('POST', `/driver/calls/${callId}/safe-number-calls`, { body, idempotencyKey: keyFor({ body, round }) });
      setRound(round + 1);
      setNumber(safe_number);
      await Linking.openURL(`tel:${safe_number}`).catch(() => {});
    });

  return (
    <>
      <LinkRow icon="call" title="안심번호로 전화하기" sub="승객의 실제 번호는 보이지 않아요." disabled={busy} onPress={call} />
      {number ? <Note title={`안심번호 ${number}`}>전화 앱이 열리지 않으면 이 번호로 걸어 주세요.</Note> : null}
      <Failure>{error}</Failure>
    </>
  );
}
