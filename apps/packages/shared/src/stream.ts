import { useEffect, useRef } from 'react';

import type { Api } from './api';
import { STREAM_URL } from './session';

const RETRY_MS = 3000;
const PING_MS = 30_000;
const REFRESH = { customer: '/customer/auth/me', driver: '/driver/cases?size=1' };

export type StreamEvent = { type: string; data: any };

export function useStream(app: 'customer' | 'driver', api: Api, onEvent: (event: StreamEvent) => void) {
  const latest = useRef(onEvent);
  useEffect(() => {
    latest.current = onEvent;
  });

  useEffect(() => {
    let stopped = false;
    let socket: WebSocket | undefined;
    let retry: ReturnType<typeof setTimeout>;
    let ping: ReturnType<typeof setInterval>;

    const connect = async () => {
      await api.request('GET', REFRESH[app]).catch(() => {});
      const token = api.getTokens()?.access_token;
      if (stopped || !token) return;
      const opened = new WebSocket(`${STREAM_URL}/api/v1/${app}/stream`);
      socket = opened;
      opened.onopen = () => {
        opened.send(JSON.stringify({ type: 'auth', data: { access_token: token } }));
        ping = setInterval(() => opened.send('ping'), PING_MS);
      };
      opened.onmessage = ({ data }) => latest.current(JSON.parse(data));
      opened.onclose = () => {
        clearInterval(ping);
        if (!stopped) retry = setTimeout(connect, RETRY_MS * (1 + Math.random()));
      };
    };
    void connect();
    return () => {
      stopped = true;
      clearTimeout(retry);
      clearInterval(ping);
      socket?.close();
    };
  }, [app, api]);
}
