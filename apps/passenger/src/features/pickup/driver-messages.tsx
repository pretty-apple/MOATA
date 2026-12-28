import { Note, useStream } from '@moata/shared';
import { useState } from 'react';
import { View } from 'react-native';

import { api } from '../auth/api';

type Message = { message_id: string; call_id: string; body: string; sent_at: string };
const received = new Map<string, Message[]>();

export function DriverMessages({ callId, ride }: { callId: string; ride: string }) {
  const [messages, setMessages] = useState(received.get(ride) ?? []);
  useStream('customer', api, ({ type, data }) => {
    if (type !== 'message.received' || data.call_id !== callId) return;
    const old = received.get(ride) ?? [];
    if (old.some((one) => one.message_id === data.message_id)) return;
    received.set(ride, [...old, data]);
    setMessages([...old, data]);
  });

  return (
    <View accessibilityLiveRegion="polite" style={{ gap: 20 }}>
      {messages.map((message) => (
        <Note key={message.message_id} title={`기사님 메시지 · ${new Date(message.sent_at).toLocaleTimeString('ko-KR', { timeStyle: 'short' })}`}>
          {message.body}
        </Note>
      ))}
    </View>
  );
}
