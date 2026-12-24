import { Button, Failure, Note, useStream, useTask } from '@moata/shared';
import { useState } from 'react';
import { Linking } from 'react-native';

import { api } from '../auth/api';

type Shared = { location_share_id: string; shared_at: string; call_id: string; lat: number; lng: number; note: string | null };

export function PassengerLocation({ callId }: { callId: string }) {
  const [shared, setShared] = useState<Shared | null>(null);
  const opening = useTask();
  useStream('driver', api, ({ type, data }) => {
    if (type === 'passenger.location_shared' && data.call_id === callId) setShared(data);
  });
  if (!shared) return null;

  return (
    <>
      <Note title={`승객이 위치를 보냈어요 · ${new Date(shared.shared_at).toLocaleTimeString('ko-KR', { timeStyle: 'short' })}`}>
        {`${shared.note ? `${shared.note}\n` : ''}배정된 승차 지점과 시각은 그대로예요.`}
      </Note>
      <Button kind="soft" title="지도에서 보기" onPress={() => opening.run(() => Linking.openURL(`https://map.kakao.com/link/map/${encodeURIComponent('승객 위치')},${shared.lat},${shared.lng}`))} />
      <Failure>{opening.error}</Failure>
    </>
  );
}
