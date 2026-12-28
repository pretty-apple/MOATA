import { ApiError, Button, Check, Failure, Field, Note, useIdempotencyKey, useTask } from '@moata/shared';
import { useState } from 'react';

import { api } from '../auth/api';
import { canCancel, canEnd, endPath, preferencesPath, reasons, type Preferences } from './controls';
import { useDuty } from './provider';

export function ShiftSettings() {
  const { duty, state: { me, current, error } } = useDuty();
  const request = api.inSession(api.getSession());
  const task = useTask();
  const [prefs, setPrefs] = useState<Preferences>();
  const [ending, setEnding] = useState(false);
  const shiftId = me?.shift?.shift_id;

  function update(change?: Partial<Preferences>) {
    void task.run(async () => {
      const next = await request<Preferences>(change ? 'PATCH' : 'GET', preferencesPath, { body: change });
      setPrefs(next);
      if (change) await duty.load();
    });
  }

  function finish() {
    void task.run(async () => {
      setEnding(false);
      await duty.sync();
      const latest = duty.get();
      if (!latest.me || !shiftId || !canEnd(latest.me, latest.current) || latest.me?.shift?.shift_id !== shiftId)
        throw new ApiError(409, 'STALE_SHIFT', '근무가 바뀌었어요. 다시 확인해 주세요.');
      try {
        // 이 경로에는 근무 ID가 없으므로 인증 갱신 뒤 새 근무에 재전송하지 않는다.
        const result = await request<{ shift_id: string; duty_status: string }>('POST', endPath, { canResend: () => false });
        if (result.shift_id === shiftId && result.duty_status === 'OFFLINE' && duty.get().me?.shift?.shift_id === shiftId)
          duty.set({ me: { ...latest.me, shift: null }, current: null });
      } finally {
        await duty.load();
      }
    });
  }

  return <>
    <Failure>{task.error}</Failure>
    {prefs ? <>
      <Check label="배차 알림 받기" checked={prefs.is_dispatch_notification_enabled} disabled={task.busy}
        onChange={() => update({ is_dispatch_notification_enabled: !prefs.is_dispatch_notification_enabled })} />
      <Check label="동승 배차 받기" checked={prefs.is_pool_dispatch_enabled} disabled={task.busy}
        onChange={() => update({ is_pool_dispatch_enabled: !prefs.is_pool_dispatch_enabled })} />
      <Note title="다음 요청부터 적용돼요">알림을 꺼도 영업 중에는 앱에 요청이 표시돼요.</Note>
      <Button kind="plain" title="설정 닫기" disabled={task.busy} onPress={() => setPrefs(undefined)} />
    </> : <Button kind="soft" title="배차 설정" busy={task.busy} onPress={() => update()} />}
    {shiftId && !error && canEnd(me, current) ? ending ? <>
      <Note title="영업을 마칠까요?">배차 요청과 위치 공유가 중단돼요.</Note>
      <Button title="영업 종료 확인" busy={task.busy} onPress={finish} />
      <Button kind="plain" title="계속 영업하기" onPress={() => setEnding(false)} />
    </> : <Button kind="plain" title="영업 종료" disabled={task.busy} onPress={() => setEnding(true)} /> : null}
  </>;
}

export function CancelTrip({ id, shownVersion }: { id: string; shownVersion?: number }) {
  const { duty } = useDuty();
  const request = api.inSession(api.getSession());
  const task = useTask();
  const keyFor = useIdempotencyKey();
  const [version, setVersion] = useState<number>();
  function prepare() {
    void task.run(async () => {
      // 근무 순번을 운행 순번으로 추측하지 않고 D8의 취소 기준을 확인한다.
      const latest = await request<{ trip_id: string; status: string; state_version: number }>('GET', '/driver/trips/' + encodeURIComponent(id));
      if (latest.trip_id !== id || latest.status !== 'ASSIGNED' ||
          (shownVersion !== undefined && shownVersion !== latest.state_version) ||
          !canCancel(duty.get().current, id, latest.state_version)) {
        await duty.load();
        throw new ApiError(409, 'STALE_TRIP', '배차 상태가 바뀌었어요. 다시 확인해 주세요.');
      }
      setVersion(latest.state_version);
    });
  }
  const [reason, choose] = useState<keyof typeof reasons>();
  const [text, setText] = useState('');
  function cancel() {
    if (!reason || version === undefined) return;
    void task.run(async () => {
      const body = { state_version: version, reason, ...(text.trim() ? { detail: text.trim() } : {}) };
      const path = '/driver/trips/' + encodeURIComponent(id) + '/cancellation';
      const valid = () => duty.isOpen() && canCancel(duty.get().current, id, version);
      await duty.sync();
      if (!valid()) throw new ApiError(409, 'STALE_TRIP', '배차 상태가 바뀌어 취소할 수 없어요.');
      try {
        const result = await request<{ trip_id: string; status: string }>('POST', path,
          { body, idempotencyKey: keyFor({ path, body }), canResend: valid });
        if (result.trip_id === id && result.status === 'CANCELED' && valid()) duty.set({ current: null });
      } finally {
        await duty.load();
      }
    });
  }
  if (version === undefined) return <><Failure>{task.error}</Failure><Button kind="plain" title="출발 전 배차 취소" busy={task.busy} onPress={prepare} /></>;
  return <>
    <Note title="취소 사유를 선택해 주세요">{reason === 'VEHICLE_BREAKDOWN' ? '차량 고장으로 취소하면 영업과 승객 호출이 종료돼요.' : '취소하면 현재 배차를 해제하고 승객의 택시를 다시 찾을 수 있어요.'}</Note>
    {(Object.keys(reasons) as (keyof typeof reasons)[]).map(r =>
      <Check key={r} label={reasons[r]} checked={r === reason} disabled={task.busy} onChange={() => choose(r)} />)}
    <Field maxLength={500} label="상세 사유 (선택)" value={text} onChangeText={setText} editable={!task.busy} />
    <Failure>{task.error}</Failure>
    <Button title="배차 취소 확정" disabled={!reason} busy={task.busy} onPress={cancel} />
    <Button kind="plain" title="배차 유지" disabled={task.busy} onPress={() => setVersion(undefined)} />
  </>;
}
