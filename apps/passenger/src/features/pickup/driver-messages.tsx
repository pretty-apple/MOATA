import { Note, useStream } from '@moata/shared';
import { useState } from 'react';

import { api } from '../auth/api';

type Message = { message_id: string; call_id: string; body: string; sent_at: string };

export function DriverMessages({ callId }: { callId: string }) {
  const [messages, setMessages] = useState<Message[]>([]);
  useStream('customer', api, ({ type, data }) => {
    if (type !== 'message.received' || data.call_id !== callId) return;
    setMessages((old) => (old.some((one) => one.message_id === data.message_id) ? old : [...old, data]));
  });

  return messages.map((message) => (
    <Note key={message.message_id} title={`기사님 메시지 · ${new Date(message.sent_at).toLocaleTimeString('ko-KR', { timeStyle: 'short' })}`}>
      {message.body}
    </Note>
  ));
}
