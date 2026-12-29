import { useCallback, useEffect, useRef, useSyncExternalStore } from 'react';

import type { Api } from './api';
import type { StreamEvent } from './sequence';
import { STREAM_URL } from './session';
import { openSocket } from './socket';

const REFRESH = { customer: '/customer/auth/me', driver: '/driver/cases?size=1' };

type App = 'customer' | 'driver';
type Listener = (event: StreamEvent) => void;

const streams = new Map<string, { listeners: Set<Listener>; send: (message: object) => boolean; restart: () => void; close: () => void }>();

function open(app: App, api: Api, session: number) {
  const listeners = new Set<Listener>();
  const request = api.inSession(session);
  const socket = openSocket({
    refresh: () => request('GET', REFRESH[app]),
    getToken: () => (api.getSession() === session ? api.getTokens()?.access_token : undefined),
    create: () => new WebSocket(`${STREAM_URL}/api/v1/${app}/stream`),
    onEvent: (event) => {
      if (api.getSession() === session) listeners.forEach((listen) => listen(event));
    },
  });
  return { listeners, ...socket };
}

export const restartStream = (app: App, api: Api) => streams.get(`${app}/${api.getSession()}`)?.restart();

/** 로그인 하나에 연결 하나를 함께 쓴다. 계정이 바뀌면 이전 연결을 닫고 새로 연다. */
export function useStream(app: App, api: Api, onEvent: Listener) {
  const session = useSyncExternalStore(api.subscribe, api.getSession, api.getSession);
  const key = `${app}/${session}`;
  const latest = useRef(onEvent);
  useEffect(() => {
    latest.current = onEvent;
  });

  useEffect(() => {
    const stream = streams.get(key) ?? open(app, api, session);
    const listen: Listener = (event) => latest.current(event);
    streams.set(key, stream);
    stream.listeners.add(listen);
    return () => {
      stream.listeners.delete(listen);
      if (stream.listeners.size) return;
      streams.delete(key);
      stream.close();
    };
  }, [app, api, session]);

  return useCallback((message: object) => (api.getSession() === session && streams.get(key)?.send(message)) || false, [api, session, key]);
}
