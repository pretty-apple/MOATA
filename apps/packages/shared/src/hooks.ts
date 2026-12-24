import { randomUUID } from 'expo-crypto';
import { useRef, useState } from 'react';

import { ApiError } from './api';

/** 버튼 하나가 하는 일. 끝나기 전에 다시 눌러도 한 번만 하고, 실패하면 보여 줄 문장을 남긴다. */
export function useTask() {
  const running = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function run(task: () => Promise<unknown>) {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setError('');
    try {
      await task();
    } catch (e) {
      if (!(e instanceof ApiError)) console.error(e);
      setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.');
    } finally {
      running.current = false;
      setBusy(false);
    }
  }
  return { busy, error, run };
}

/** 같은 내용을 다시 보내면 같은 키를 준다. 답을 못 받고 다시 눌러도 두 번 가입되지 않는다. */
export function useIdempotencyKey() {
  const last = useRef({ body: '', key: '' });
  return (value: unknown) => {
    const body = JSON.stringify(value);
    if (last.current.body !== body) last.current = { body, key: randomUUID() };
    return last.current.key;
  };
}
