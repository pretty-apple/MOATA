import { Button, Failure, Field, Rows, useIdempotencyKey, useTask } from '@moata/shared';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';

import { api } from '../auth/api';

type Message = { message_id: string; sender_type: 'DRIVER' | 'CUSTOMER'; body: string };

export function Messages({ callId }: { callId: string }) {
  const [items, setItems] = useState<Message[]>([]);
  const [text, setText] = useState('');
  const [round, setRound] = useState(0);
  const keyFor = useIdempotencyKey();
  const loading = useTask();
  const sending = useTask();
  const path = `/driver/calls/${callId}/messages`;
  const load = () => loading.run(async () => setItems((await api.request<{ items: Message[] }>('GET', path)).items));

  useFocusEffect(
    useCallback(() => {
      void load();
      const timer = setInterval(load, 5000);
      return () => clearInterval(timer);
    }, [callId]),
  );

  const send = () =>
    sending.run(async () => {
      const body = { body: text.trim() };
      await api.request('POST', path, { body, idempotencyKey: keyFor({ body, round }) });
      setRound(round + 1);
      setText((now) => (now.trim() === body.body ? '' : now));
      await load();
    });

  return (
    <>
      {items.length ? <Rows items={items.map((m) => [m.sender_type === 'DRIVER' ? '나' : '승객', m.body])} /> : null}
      <Failure>{loading.error}</Failure>
      <Field
        label="승객에게 메시지" value={text} onChangeText={setText} maxLength={500}
        right={<Button small kind="soft" title="보내기" busy={sending.busy} disabled={!text.trim()} onPress={send} />}
      />
      <Failure>{sending.error}</Failure>
    </>
  );
}
