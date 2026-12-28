import { useEffect, useRef } from 'react';

import type { Api } from './api';
import { STREAM_URL } from './session';

const RETRY_MS = 3000;
const PING_MS = 30_000;
const REFRESH = { customer: '/customer/auth/me', driver: '/driver/cases?size=1' };

type App = 'customer' | 'driver';
type Listener = (event: StreamEvent) => void;
export type StreamEvent = { type: string; scope_id?: string; data: any };

const streams = new Map<App, { listeners: Set<Listener>; close: () => void }>();

function open(app: App, api: Api) {
  const listeners = new Set<Listener>();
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
    opened.onmessage = ({ data }) => {
      const event = JSON.parse(data);
      listeners.forEach((listen) => listen(event));
    };
    opened.onclose = () => {
      clearInterval(ping);
      if (!stopped) retry = setTimeout(connect, RETRY_MS * (1 + Math.random()));
    };
  };
  void connect();
  const close = () => {
    stopped = true;
    clearTimeout(retry);
    clearInterval(ping);
    socket?.close();
  };
  return { listeners, close };
}

export function useStream(app: App, api: Api, onEvent: Listener) {
  const latest = useRef(onEvent);
  useEffect(() => {
    latest.current = onEvent;
  });

  useEffect(() => {
    const stream = streams.get(app) ?? open(app, api);
    const listen: Listener = (event) => latest.current(event);
    streams.set(app, stream);
    stream.listeners.add(listen);
    return () => {
      stream.listeners.delete(listen);
      if (stream.listeners.size) return;
      streams.delete(app);
      stream.close();
    };
  }, [app, api]);
}
