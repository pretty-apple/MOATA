import type { StreamEvent } from './sequence.ts';

const RETRY_MS = 3000;
const PING_MS = 30_000;
const REFUSED = [4403, 4409];

type Links = {
  refresh: () => Promise<unknown>;
  getToken: () => string | undefined;
  create: () => WebSocket;
  onEvent: (event: StreamEvent) => void;
};

export function openSocket({ refresh, getToken, create, onEvent }: Links) {
  let stopped = false;
  let isAuthed = false;
  let socket: WebSocket | undefined;
  let retry: ReturnType<typeof setTimeout>;
  let ping: ReturnType<typeof setInterval>;

  const connect = async () => {
    await refresh().catch(() => {});
    const token = getToken();
    if (stopped || !token) return;
    const opened = create();
    socket = opened;
    opened.onopen = () => {
      opened.send(JSON.stringify({ type: 'auth', data: { access_token: token } }));
      ping = setInterval(() => opened.send('ping'), PING_MS);
    };
    opened.onmessage = ({ data }) => {
      if (stopped) return;
      let event: StreamEvent;
      try {
        event = JSON.parse(data);
      } catch {
        return;
      }
      if (typeof event?.type !== 'string') return;
      if (event.type === 'auth.ok') isAuthed = true;
      onEvent(event);
    };
    opened.onclose = ({ code }) => {
      isAuthed = false;
      clearInterval(ping);
      if (!stopped && !REFUSED.includes(code)) retry = setTimeout(connect, RETRY_MS * (1 + Math.random()));
    };
  };
  void connect();
  return {
    /** 인증된 연결이 있을 때만 보낸다. 못 보낸 것은 쌓아 두지 않는다. */
    send(message: object) {
      if (!isAuthed || socket?.readyState !== 1) return false;
      socket.send(JSON.stringify(message));
      return true;
    },
    close() {
      stopped = true;
      isAuthed = false;
      clearTimeout(retry);
      clearInterval(ping);
      socket?.close();
    },
  };
}
