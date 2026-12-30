import { ApiError, socketUrl } from '@moata/shared';

import { api } from '../auth/api';

const REPLY_MS = 27_000;

export type Answered = { status: 'IN_CALL' | 'COMPLETED' | 'NO_ANSWER'; speech_text: string | null };
export type Live = ReturnType<typeof openLive>;

export function openLive(requestId: string, turn: 1 | 2, isAuto: boolean) {
  const socket = new WebSocket(socketUrl(`/driver/contact-requests/${requestId}/voice`));
  const waiting: (string | Uint8Array<ArrayBuffer>)[] = [];
  let hear = (_: boolean) => {};
  const heard = new Promise<boolean>((resolve) => (hear = resolve));
  const reply = new Promise<Answered | null>((resolve, reject) => {
    socket.onmessage = ({ data }) => {
      const said = JSON.parse(data);
      hear(said.type === 'heard');
      if (said.type === 'heard') return;
      if (said.type === 'answer') resolve(said.data);
      else if (said.data.code === 'ANSWER_IN_PROGRESS') resolve(null);
      else reject(new ApiError(0, said.data.code, said.data.message));
    };
    socket.onclose = () => {
      hear(false);
      resolve(null);
    };
  });
  reply.catch(() => {});
  socket.onopen = () => waiting.splice(0).forEach(send);

  const send = (part: string | Uint8Array<ArrayBuffer>) => {
    if (socket.readyState === WebSocket.CONNECTING) waiting.push(part);
    else if (socket.readyState === WebSocket.OPEN) {
      try {
        socket.send(part);
      } catch {
        socket.close();
      }
    }
  };
  const close = () => {
    waiting.length = 0;
    socket.close();
  };
  return {
    start: (sampleRate: number) => send(JSON.stringify({ type: 'start', data: { access_token: api.getTokens()?.access_token, turn, sample_rate: sampleRate, is_auto: isAuto } })),
    send,
    close,
    heard,
    async finish(): Promise<Answered | null> {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        if (socket.readyState !== WebSocket.OPEN) return null;
        send(JSON.stringify({ type: 'end' }));
        return await Promise.race([reply, new Promise<null>((resolve) => (timer = setTimeout(() => resolve(null), REPLY_MS)))]);
      } finally {
        clearTimeout(timer);
        close();
      }
    },
  };
}
