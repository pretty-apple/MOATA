import { Failure, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';

import { Messages } from '../../features/boarding/messages';
import { Passengers } from '../../features/boarding/passengers';

export default function Call() {
  const router = useRouter();
  const { callId, tripId, participantIds } = useLocalSearchParams<{ callId: string; tripId?: string; participantIds?: string }>();
  const ids = participantIds?.split(',').filter(Boolean) ?? [];
  return (
    <Screen
      label="승차 확인" title="승객을 확인해 주세요" subtitle="실제로 탄 승객만 고르세요."
      onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}>
      {tripId && ids.length ? (
        <Passengers key={`${callId}/${tripId}`} callId={callId} tripId={tripId} participantIds={ids} />
      ) : (
        <Failure>승객 정보를 찾지 못했어요. 운행 화면에서 다시 열어 주세요.</Failure>
      )}
      <Messages key={callId} callId={callId} />
    </Screen>
  );
}
