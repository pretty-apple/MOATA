import { Button, Note, Rows, koreaTime, type IconName } from '@moata/shared';
import { useState } from 'react';

import { api } from '../auth/api';
import type { Assigned } from './assignment';
import { arrivalText, distanceText, isLate, type Car } from './car-location';

type Row = [string, string, IconName];

export function CarPanel({ car, trip, isBlocked, onRefresh }: { car: Car | null; trip: Assigned; isBlocked: boolean; onRefresh: () => Promise<void> }) {
  const [openedAt] = useState(Date.now);
  const [isBusy, setBusy] = useState(false);
  const late = car ? isLate(car, api.clock.now()) : Date.now() - openedAt > 15_000;
  const away = car && !isBlocked && distanceText(car, trip.pickup ?? {});
  const arrival = isBlocked || late ? null : arrivalText(trip.driver_eta_seconds);
  const rows: Row[] = [
    ...(arrival ? [['차량 도착', arrival, 'taxi'] as Row] : []),
    ...(away ? [[late ? '마지막 위치' : '차량 위치', away, 'pin'] as Row] : []),
    ...(car ? [['위치 갱신', `${koreaTime(car.recorded_at)}:${car.recorded_at.slice(17, 19)}`, 'clock'] as Row] : []),
  ];
  async function refresh() {
    setBusy(true);
    await onRefresh().finally(() => setBusy(false));
  }
  return (
    <>
      {rows.length ? <Rows items={rows} /> : null}
      {car && !late ? null : (
        <>
          <Note title={late ? '위치 확인이 늦어지고 있어요' : '차량 위치를 기다리고 있어요'}>{isBlocked ? undefined : '승차 지점에서 차량 번호를 확인해 주세요.'}</Note>
          <Button kind="soft" title="새로고침" busy={isBusy} onPress={() => void refresh()} />
        </>
      )}
    </>
  );
}
