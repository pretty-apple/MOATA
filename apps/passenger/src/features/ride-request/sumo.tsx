import { Button, Failure, Note, Rows, useIdempotencyKey, useTask } from '@moata/shared';
import { useEffect, useState, useSyncExternalStore } from 'react';

import { api } from '../auth/api';
import { getPoolEstimate, type PoolEstimate } from './api';
import type { RideRoute } from './handoff';

export const isSumo = process.env.EXPO_PUBLIC_SUMO === '1';
type Point = { lat: number; lng: number };
type Live = {
  call: RideRoute & { headcount: number; group_id?: string; route_plan_id?: string };
  stations: { mine: string; other: string };
  ready: boolean; guided: boolean; meters: number; walker: Point; car: Point | null;
};
let live: Live | null = null;
const listeners = new Set<() => void>();
function subscribe(fn: () => void) {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}
const snapshot = () => live;
export const useJamsil = () => useSyncExternalStore(subscribe, snapshot, snapshot);
export const walkingPoint = () => live?.walker ?? null;

export function useSumoSession(loggedIn: boolean, session: number) {
  useEffect(() => {
    if (!isSumo || !loggedIn) return;
    const request = api.inSession(session);
    let ended = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      const current = await request<Live>('GET', '/customer/sumo').catch(() => null);
      if (ended) return;
      live = current;
      listeners.forEach(fn => fn());
      timer = setTimeout(refresh, 1200);
    }
    void refresh();
    return () => { ended = true; clearTimeout(timer); live = null; };
  }, [loggedIn, session]);
}

const won = (fare?: number | null) => fare == null ? '확인 중' : fare.toLocaleString('ko-KR') + '원';

export function SumoRecent({ open }: { open: (id: string) => void }) {
  const state = useJamsil();
  const [selected, select] = useState(false);
  const [price, setPrice] = useState<PoolEstimate>();
  const keyFor = useIdempotencyKey();
  const { run, error, busy } = useTask();
  if (!state) return <Note title="잠실 SUMO 연결 확인 중">Mac의 주소와 Wi-Fi를 확인해 주세요.</Note>;
  const { call, ready, guided } = state;
  const label = call.destination.name + ' · ' + (call.headcount === 2 ? '친구와 2명' : '1명');
  const estimate = () => run(async () => {
    setPrice(await getPoolEstimate(call, call.headcount));
    select(true);
  });
  const ask = () => run(async () => {
    const body = { ...call, ready_at: new Date(api.clock.past() ?? Date.now()).toISOString() };
    const made = await api.request<{ call_id: string }>('POST', '/customer/calls', { body, idempotencyKey: keyFor(call) });
    open(made.call_id);
  });
  const shared = price?.options.find(o => o.mode === 'EXTERNAL_POOL');
  return <>
    <Note title={selected ? call.origin.name + ' → ' + label : '최근에 간 곳'}>
      {ready ? '동문 승차장 · 등록 카드로 결제해요.' : guided ? '동문까지 ' + state.meters + ' m · 300 m 앞에서 신청할 수 있어요.' : '기사님이 동문 안내를 시작하면 신청할 수 있어요.'}
    </Note>
    <Failure>{error}</Failure>
    {selected ? <>
      <Rows items={[['일반 승차 예상', won(price?.solo_fare_estimate_krw)], ['같이 타기 최저 예상', won(shared?.min_fare_estimate_krw)]]} />
      <Button title="같이 타기" disabled={!ready || !call.group_id} busy={busy} onPress={ask} />
      <Button kind="plain" title="다시 선택" disabled={busy} onPress={() => select(false)} />
    </> : <Button title={label} busy={busy} onPress={estimate} />}
  </>;
}
