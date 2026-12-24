import { Note, STREAM_URL } from '@moata/shared';
import { useEffect, useState } from 'react';

import { api } from '../auth/api';

type Message = { message_id: string; call_id: string; body: string; sent_at: string };
const RETRY_MS = 3000;
const PING_MS = 30_000;

export function DriverMessages({ callId }: { callId: string }) {
  const [messages, setMessages] = useState<Message[]>([]);

  useEffect(() => {
    let stopped = false;
    let socket: WebSocket | undefined;
    let retry: ReturnType<typeof setTimeout>;
    let ping: ReturnType<typeof setInterval>;

    const connect = async () => {
      await api.request('GET', '/customer/auth/me').catch(() => {});
      const token = api.getTokens()?.access_token;
      if (stopped || !token) return;
      const opened = new WebSocket(`${STREAM_URL}/api/v1/customer/stream`);
      socket = opened;
      opened.onopen = () => {
        opened.send(JSON.stringify({ type: 'auth', data: { access_token: token } }));
        ping = setInterval(() => opened.send('ping'), PING_MS);
      };
      opened.onmessage = ({ data }) => {
        const event = JSON.parse(data);
        if (event.type !== 'message.received' || event.data.call_id !== callId) return;
        setMessages((old) => (old.some((one) => one.message_id === event.data.message_id) ? old : [...old, event.data]));
      };
      opened.onclose = () => {
        clearInterval(ping);
        if (!stopped) retry = setTimeout(connect, RETRY_MS);
      };
    };
    void connect();
    return () => {
      stopped = true;
      clearTimeout(retry);
      clearInterval(ping);
      socket?.close();
    };
  }, [callId]);

  return messages.map((message) => (
    <Note key={message.message_id} title={`기사님 메시지 · ${new Date(message.sent_at).toLocaleTimeString('ko-KR', { timeStyle: 'short' })}`}>
      {message.body}
    </Note>
  ));
}
