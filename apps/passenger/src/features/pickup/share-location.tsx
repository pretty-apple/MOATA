import { Button, Failure, Field, Note, useTask } from '@moata/shared';
import * as Location from 'expo-location';
import { useState } from 'react';
import { View } from 'react-native';

import { api } from '../auth/api';

export function ShareLocation({ callId }: { callId: string }) {
  const [note, setNote] = useState('');
  const [result, setResult] = useState('');
  const { busy, error, run } = useTask();

  const send = () =>
    run(async () => {
      setResult('');
      const here = await Location.requestForegroundPermissionsAsync()
        .then(({ granted }) => (granted ? Location.getCurrentPositionAsync({ accuracy: Location.Accuracy.High }) : null))
        .catch(() => null);
      if (!here) return setResult('위치를 알 수 없어요. 휴대폰 설정에서 위치 사용을 허용해 주세요.');
      const body = { lat: here.coords.latitude, lng: here.coords.longitude, note: note.trim() || null };
      const { shared_at } = await api.request<{ shared_at: string }>('POST', `/customer/calls/${callId}/location-shares`, { body });
      setResult(`${new Date(shared_at).toLocaleTimeString('ko-KR', { timeStyle: 'short' })}에 위치를 보냈어요.`);
    });

  return (
    <>
      <Note title="기사님께 내 위치 보내기">누를 때 한 번만 보내요. 승차 지점과 시각은 그대로예요.</Note>
      <Field label="위치 설명 (선택)" value={note} onChangeText={setNote} maxLength={200} placeholder="예: 파란색 3번 표지판 앞이에요" />
      <Failure>{error}</Failure>
      <View accessibilityLiveRegion="polite">{result ? <Note title={result} /> : null}</View>
      <Button kind="soft" title="내 위치 보내기" busy={busy} onPress={send} />
    </>
  );
}
