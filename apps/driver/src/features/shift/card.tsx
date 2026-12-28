import { ApiError, Button, Failure, Note, Rows, useTask } from '@moata/shared';
import { ActivityIndicator } from 'react-native';

import { vehicleRows } from '../application/labels';
import { locationProblem } from '../location/permission';
import { blockReason, type DutyStatus } from './duty';
import { useDuty } from './provider';

const STATUS: Record<DutyStatus, string> = { OFFLINE: '영업 전', ONLINE: '배차 대기', ASSIGNED: '배차 확정', ON_TRIP: '운행 중' };

export function DutyCard() {
  const { duty, state } = useDuty();
  const { me, current, error } = state;
  const starting = useTask();

  const start = () =>
    starting.run(async () => {
      const problem = await locationProblem(true);
      if (problem) throw new ApiError(0, 'NO_LOCATION', problem);
      await duty.start();
    });

  if (!me || !current)
    return error ? (
      <>
        <Failure>{error}</Failure>
        <Button kind="soft" title="영업 상태 다시 확인" onPress={() => void duty.load()} />
      </>
    ) : <ActivityIndicator accessibilityLabel="영업 상태를 불러오는 중" />;

  const reason = blockReason(me);
  return (
    <>
      <Failure>{error}</Failure>
      {me.shift ? (
        <>
          {current.duty_status === 'ONLINE' && !current.pending_request ? (
            <Note title="배차를 기다리고 있어요">{me.is_pool_dispatch_enabled ? '요청이 오면 바로 알려 드려요.' : '동승 배차를 꺼 둬서 동승 요청은 오지 않아요.'}</Note>
          ) : null}
          {state.locationProblem ? <Note title="위치를 보내지 못하고 있어요">{`${state.locationProblem} 위치가 없으면 배차를 받을 수 없어요.`}</Note> : null}
          <Rows items={[['영업 상태', STATUS[current.duty_status]], ...(state.locationProblem ? [] : [['내 위치', '사용 중'] as [string, string]])]} />
        </>
      ) : (
        <>
          {me.vehicle ? <Rows items={vehicleRows(me.vehicle)} /> : null}
          {reason ? <Note title="아직 영업을 시작할 수 없어요">{reason}</Note> : <Note title="영업 중에는 위치를 함께 보내요">가까운 승차장의 배차를 제안하는 데 써요. 앱을 켜 두어야 해요.</Note>}
          <Failure>{starting.error}</Failure>
          <Button title="배차 대기 시작" busy={starting.busy} disabled={!!reason} onPress={start} />
        </>
      )}
    </>
  );
}
