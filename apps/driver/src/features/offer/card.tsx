import { Button, Note } from '@moata/shared';
import { useRouter } from 'expo-router';

import { AssignedTrip } from './assigned-trip';
import { changeOf } from './change';
import { requestOf } from './offer';
import { useOffer } from './watch';

/** 홈에 보일 배차 요청과 확정된 운행. 없으면 아무것도 그리지 않는다. */
export function OfferCard() {
  const router = useRouter();
  const { current, notice } = useOffer();
  const trip = current?.trip;
  const request = requestOf(current);
  return (
    <>
      {notice ? <Note title={notice} /> : null}
      {changeOf(current) ? <Button title="승차장 변경 제안 보기" onPress={() => router.navigate('/pickup-change')} /> : null}
      {trip ? <AssignedTrip current={current!} trip={trip} /> : request ? (
        <Button title="새 배차 요청 보기" onPress={() => router.navigate({ pathname: '/offer/[id]', params: { id: request.proposal_id } })} />
      ) : null}
    </>
  );
}
