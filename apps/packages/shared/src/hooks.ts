import { randomUUID } from 'expo-crypto';
import { useRef, useState } from 'react';

import { ApiError } from './api';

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

export function useIdempotencyKey() {
  const last = useRef({ body: '', key: '' });
  return (value: unknown) => {
    const body = JSON.stringify(value);
    if (last.current.body !== body) last.current = { body, key: randomUUID() };
    return last.current.key;
  };
}
