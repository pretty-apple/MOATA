import { Button, Failure, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';

import { useSession } from '../../features/auth/api';
import { MainBar } from '../../features/entry/main-bar';
import { Messages } from '../../features/boarding/messages';
import { PassengerLocations } from '../../features/boarding/passenger-locations';
import { Passengers } from '../../features/boarding/passengers';
import { AssignedCall } from '../../features/offer/assigned-call';

export default function Call() {
  const { session } = useSession();
  const { callId, tripId, participantIds, assigned } = useLocalSearchParams<{ callId: string; tripId?: string; participantIds?: string; assigned?: string }>();
  if (assigned && tripId)
    return (
      <AssignedCall key={session} callId={callId} tripId={tripId}>
        {(ids) => <Boarding callId={callId} tripId={tripId} ids={ids} />}
      </AssignedCall>
    );
  return <Boarding key={session} callId={callId} tripId={tripId} ids={participantIds?.split(',').filter(Boolean) ?? []} />;
}

function Boarding({ callId, tripId, ids }: { callId: string; tripId?: string; ids: string[] }) {
  const router = useRouter();
  return (
    <Screen
      label="승차 확인" title="승객을 확인해 주세요" subtitle="실제로 탄 승객만 고르세요."
      onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))} bar={<MainBar active="운행" disabled />}>
      <PassengerLocations key={`location/${callId}`} callId={callId} participantIds={ids} />
      {tripId && ids.length ? (
        <Passengers key={`${callId}/${tripId}/${ids.join(',')}`} callId={callId} tripId={tripId} participantIds={ids} />
      ) : (
        <Failure>승객 정보를 찾지 못했어요. 운행 화면에서 다시 열어 주세요.</Failure>
      )}
      <Messages key={callId} callId={callId} />
      {tripId ? <Button kind="plain" title="차에서 물건을 찾았어요" onPress={() => router.push({ pathname: '/found-items', params: { tripId } })} /> : null}
    </Screen>
  );
}
