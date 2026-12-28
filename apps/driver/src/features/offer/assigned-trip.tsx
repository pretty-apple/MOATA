import { Button, Note, Rows, koreaTime } from '@moata/shared';
import { useRouter } from 'expo-router';

import { CancelTrip } from '../shift/settings';
import { canCancel } from '../shift/controls';
import { isRiding, type Current, type Trip } from './offer';

export function AssignedTrip({ current, trip }: { current: Current; trip: Trip }) {
  const router = useRouter();
  const dropoffs = trip.stops.filter((stop) => stop.kind === 'DROPOFF');
  const pickupAt = trip.pickup_at ? koreaTime(trip.pickup_at) : null;
  const riding = isRiding(current);
  return (
    <>
      {riding ? (
        <Note title="운행 중이에요">하차 순서대로 가 주세요.</Note>
      ) : trip.is_pickup_blocked ? (
        <Note title="승차 지점이 막혔어요">배차는 그대로예요. 승차 지점으로 이동하지 말고 기다려 주세요. 풀리면 다시 안내할게요.</Note>
      ) : (
        <Note title="배차가 확정됐어요">{`${pickupAt ? `${pickupAt}까지 ` : ''}${trip.pickup.name}으로 가 주세요.`}</Note>
      )}
      <Rows
        items={[
          ...(riding || trip.is_pickup_blocked ? [] : ([
            ['승차 지점', trip.pickup.name],
            ['승차 칸', trip.pickup.bay_id],
            ...(trip.entrance_name ? [['출입구', trip.entrance_name]] : []),
            ['승차 시각', pickupAt ?? '확인 중'],
          ] as [string, string][])),
          ['인원', `${trip.parties.length}팀 · ${trip.parties.reduce((sum, party) => sum + party.passengers.length, 0)}명`],
        ]}
      />
      <Rows items={dropoffs.map((stop, i) => [`${i + 1}. ${stop.name}`, stop.eta ? `${koreaTime(stop.eta)} 예정` : ''])} />
      {riding ? (
        <Button kind="plain" title="차에서 물건을 찾았어요" onPress={() => router.push({ pathname: '/found-items', params: { tripId: trip.trip_id } })} />
      ) : (
        trip.parties.map((party, i) => (
          <Button
            key={party.call_id} kind="soft" title={`일행 ${i + 1} 승차 확인 (${party.passengers.length}명)`}
            onPress={() => router.push({ pathname: '/calls/[callId]', params: { callId: party.call_id, tripId: trip.trip_id, assigned: '1' } })}
          />
        ))
      )}
      {trip.state_version != null && canCancel(current, trip.trip_id, trip.state_version) ?
        <CancelTrip key={JSON.stringify([trip.trip_id, trip.state_version])} id={trip.trip_id} version={trip.state_version} /> : null}
    </>
  );
}
