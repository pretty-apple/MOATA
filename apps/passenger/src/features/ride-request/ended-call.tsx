import { Button, Failure, Note, useTask } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useRef } from 'react';

import type { CallDetail } from '../pool/entry';
import { listByStatus } from '../reservation/api';
import { endingOf } from './ending';
import { rideHref } from './handoff';

export function EndedCall({ call }: { call: CallDetail }) {
  const router = useRouter();
  const { busy, error, run } = useTask();
  const { note, canCallAgain } = endingOf(call.status, call.end_reason);

  const visit = useRef(0);
  useFocusEffect(useCallback(() => () => void visit.current++, []));

  const callAgain = () =>
    run(async () => {
      const mine = visit.current;
      const booked = call.status === 'UNMATCHED' || call.status === 'CANCELED' ? await listByStatus(call.status) : [];
      if (mine !== visit.current) return;
      const found = booked.find((one) => one.call_id === call.call_id);
      if (found) router.replace({ pathname: '/me/reservations/[reservationId]', params: { reservationId: found.reservation_id } });
      else router.replace(rideHref(call.mode === 'SOLO' ? 'SOLO' : 'PARTY', call.origin && call.destination && { origin: call.origin, destination: call.destination }, call.headcount));
    });
  return (
    <>
      <Note title={note} />
      <Failure>{error}</Failure>
      {canCallAgain ? <Button title="다시 부르기" busy={busy} onPress={callAgain} /> : null}
      {call.status === 'COMPLETED' ? <Button title="이용 내역 보기" onPress={() => router.replace('/me/trips')} /> : null}
      <Button kind="soft" title="홈으로" onPress={() => router.dismissTo('/')} />
    </>
  );
}
