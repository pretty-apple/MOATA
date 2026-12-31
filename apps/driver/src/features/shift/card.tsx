import { Button, color, Failure, Note, Rows, useTask } from '@moata/shared';
import { ActivityIndicator } from 'react-native';

import { isSumo, sumoStart } from '../location/sumo';
import { SumoGuide } from './sumo-guide';
import { findStartPlace } from '../location/permission';
import { blockReason, type DutyStatus } from './duty';
import { useDuty } from './provider';
import { EndShift } from './settings';

export const STATUS: Record<DutyStatus, string> = { OFFLINE: '영업 전', ONLINE: '배차 대기', ASSIGNED: '배차 확정', ON_TRIP: '운행 중' };

export function DutyCard() {
  const { duty, state } = useDuty();
  const { me, current, error } = state;
  const failure = error ? (
    <>
      <Failure>{error}</Failure>
      <Button kind="outline" title="영업 상태 다시 확인" onPress={() => void duty.load()} />
    </>
  ) : null;

  if (!me || !current) return failure ?? <ActivityIndicator color={color.primary} accessibilityLabel="영업 상태를 불러오는 중" />;

  const reason = blockReason(me);
  return (
    <>
      {failure}
      {me.shift ? (
        <>
          {current.duty_status === 'ONLINE' && !current.pending_request ? (
            isSumo ? <SumoGuide /> : <Note title="배차를 기다리고 있어요">{me.is_pool_dispatch_enabled ? '요청이 오면 바로 알려 드려요.' : '동승 배차를 꺼 둬서 동승 요청은 오지 않아요.'}</Note>
          ) : null}
          {state.locationProblem ? <Note tone="bad" title="위치를 보내지 못하고 있어요">{`${state.locationProblem} 위치가 없으면 배차를 받을 수 없어요.`}</Note> : <Rows items={[['내 위치', isSumo ? 'SUMO 차량' : '사용 중', 'pin']]} />}
        </>
      ) : reason ? <Note title="아직 영업을 시작할 수 없어요">{reason}</Note> : <Note title="영업 중에는 위치를 함께 보내요">배차 제안과 배정된 승객 안내에 써요. 다른 앱을 쓰거나 화면을 꺼도 영업을 끝낼 때까지 보내요.</Note>}
    </>
  );
}

export function DutyAction() {
  const { duty, state: { me, current } } = useDuty();
  const starting = useTask();
  if (!me || !current) return null;
  if (me.shift) return <EndShift key={me.shift.shift_id} kind="outline" />;
  return (
    <>
      <Failure>{starting.error}</Failure>
      <Button title="배차 대기 시작" busy={starting.busy} disabled={!!blockReason(me)} onPress={() => starting.run(() => duty.start(isSumo ? sumoStart : findStartPlace))} />
    </>
  );
}
