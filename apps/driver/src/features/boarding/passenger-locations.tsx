import { ApiError, Button, Failure, Note, useTask } from '@moata/shared';
import { useFocusEffect } from 'expo-router';
import { Fragment, useCallback, useState } from 'react';
import { Linking } from 'react-native';

import { api } from '../auth/api';

type Shared = { location_share_id: string; participant_id: string; lat: number; lng: number; note: string | null; shared_at: string };

export function PassengerLocations({ callId, participantIds }: { callId: string; participantIds: string[] }) {
  const [items, setItems] = useState<Shared[]>([]);
  const opening = useTask();

  useFocusEffect(
    useCallback(() => {
      let current = true;
      const load = () =>
        api.request<{ items: Shared[] }>('GET', `/driver/calls/${callId}/location-shares`).then(
          (found) => current && setItems(found.items),
          (e) => current && e instanceof ApiError && [403, 404].includes(e.status) && setItems([]),
        );
      void load();
      const timer = setInterval(load, 5000);
      return () => {
        current = false;
        clearInterval(timer);
      };
    }, [callId]),
  );

  return (
    <>
      {items.map((one) => (
        <Fragment key={one.participant_id}>
          <Note title={`승객 ${participantIds.indexOf(one.participant_id) + 1} 위치 · ${new Date(one.shared_at).toLocaleTimeString('ko-KR', { timeStyle: 'short' })}`}>
            {`${one.note ? `${one.note}\n` : ''}배정된 승차 지점과 시각은 그대로예요.`}
          </Note>
          <Button
            kind="soft" title="지도에서 보기"
            onPress={() => opening.run(() => Linking.openURL(`https://map.kakao.com/link/map/${encodeURIComponent('승객 위치')},${one.lat},${one.lng}`))}
          />
        </Fragment>
      ))}
      <Failure>{opening.error}</Failure>
    </>
  );
}
