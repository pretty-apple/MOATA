import { randomUUID } from 'expo-crypto';
import { ApiError, Button, Check, Failure, Field, Heading, LinkRow, Note, Pair, useIdempotencyKey, useTask } from '@moata/shared';
import { useState, type ReactNode } from 'react';
import { View } from 'react-native';

import { api } from '../auth/api';
import { canCancel, canEnd, endShift, preferencesPath, reasons, sendCancel, type Preferences } from './controls';
import { Select } from '../trip/inputs';
import { useDuty } from './provider';

export function DispatchSettings() {
  const { duty } = useDuty();
  const request = api.inSession(api.getSession());
  const task = useTask();
  const [prefs, setPrefs] = useState<Preferences>();

  function update(change?: Partial<Preferences>) {
    void task.run(async () => {
      const next = await request<Preferences>(change ? 'PATCH' : 'GET', preferencesPath, { body: change });
      setPrefs(next);
      if (change) await duty.load();
    });
  }

  return <>
    <LinkRow icon="bell" title={prefs ? '배차 설정 닫기' : '배차 설정'} disabled={task.busy} onPress={() => (prefs ? setPrefs(undefined) : update())} />
    <Failure>{task.error}</Failure>
    {prefs ? <View style={{ gap: 8, paddingBottom: 12 }}>
      <Check label="배차 알림 받기" checked={prefs.is_dispatch_notification_enabled} disabled={task.busy}
        onChange={() => update({ is_dispatch_notification_enabled: !prefs.is_dispatch_notification_enabled })} />
      <Check label="동승 배차 받기" checked={prefs.is_pool_dispatch_enabled} disabled={task.busy}
        onChange={() => update({ is_pool_dispatch_enabled: !prefs.is_pool_dispatch_enabled })} />
      <Note title="다음 요청부터 적용돼요">알림을 꺼도 영업 중에는 앱에 요청이 표시돼요.</Note>
    </View> : null}
  </>;
}

export function EndShift({ kind = 'primary', beside }: { kind?: 'primary' | 'outline'; beside?: ReactNode }) {
  const { duty, state: { me, current, error } } = useDuty();
  const request = api.inSession(api.getSession());
  const task = useTask();
  const [ending, setEnding] = useState<{ duty: typeof duty; driver: string; shift: string }>();
  const shiftId = me?.shift?.shift_id;
  const confirming = ending?.duty === duty && ending.shift === shiftId && ending.driver === me?.driver_id;

  function finish() {
    void task.run(async () => {
      setEnding(undefined);
      if (ending && confirming)
        await endShift(duty, request, ending.shift, randomUUID);
    });
  }

  const button = <Button kind={kind} title="영업 종료" busy={task.busy} onPress={() => me && shiftId && setEnding({ duty, driver: me.driver_id, shift: shiftId })} />;
  return <>
    <Failure>{task.error}</Failure>
    {shiftId && me && !error && canEnd(me, current) ? confirming ? <>
      <Note title="영업을 마칠까요?">배차 요청과 위치 공유가 중단돼요.</Note>
      <Pair left={<Button kind="outline" title="계속 영업" onPress={() => setEnding(undefined)} />}>
        <Button title="영업 종료 확인" busy={task.busy} onPress={finish} />
      </Pair>
    </> : beside ? <Pair left={button}>{beside}</Pair> : button : beside}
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
        const result = await sendCancel(duty, id, () => request<{ trip_id: string; status: string }>('POST', path,
          { body, idempotencyKey: keyFor({ path, body }), canResend: valid }));
        if (result.trip_id === id && result.status === 'CANCELED' && valid()) duty.set({ current: null });
      } finally {
        await duty.load();
      }
    });
  }
  if (version === undefined) return <><Failure>{task.error}</Failure><Button kind="plain" title="출발 전 배차 취소" busy={task.busy} onPress={prepare} /></>;
  return <>
    <Heading title="배차를 취소할까요?" />
    <Select label="취소 사유" items={Object.entries(reasons) as [keyof typeof reasons, string][]} value={reason ?? null} disabled={task.busy} onChange={choose} />
    <Field maxLength={500} label="상세 사유 (선택)" value={text} onChangeText={setText} editable={!task.busy} multiline />
    <Note tone="bad" title="취소하면 되돌릴 수 없어요">{reason === 'VEHICLE_BREAKDOWN' ? '차량 고장으로 취소하면 영업과 승객 호출이 종료돼요.' : '취소하면 현재 배차를 해제하고 승객의 택시를 다시 찾을 수 있어요.'}</Note>
    <Failure>{task.error}</Failure>
    <Pair left={<Button kind="outline" title="돌아가기" disabled={task.busy} onPress={() => setVersion(undefined)} />}>
      <Button kind="danger" title="배차 취소하기" disabled={!reason} busy={task.busy} onPress={cancel} />
    </Pair>
  </>;
}
