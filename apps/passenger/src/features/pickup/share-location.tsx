import { ApiError, Button, Failure, Field, Note, useTask } from '@moata/shared';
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
      if (!(await Location.requestForegroundPermissionsAsync()).granted) return setResult('휴대폰 설정에서 위치 사용을 허용해 주세요.');
      const here = await Location.getCurrentPositionAsync({ accuracy: Location.Accuracy.High }).catch(() => null);
      if (!here) return setResult('지금 위치를 찾지 못했어요. 휴대폰의 위치 기능이 켜져 있는지 보고 다시 눌러 주세요.');
      const body = { lat: here.coords.latitude, lng: here.coords.longitude, note: note.trim() || null };
      const { shared_at } = await api.request<{ shared_at: string }>('POST', `/customer/calls/${callId}/location-shares`, { body }).catch((e) => {
        throw e instanceof ApiError && e.code === 'INVALID_REQUEST' ? new ApiError(e.status, e.code, '위치 설명에서 전화번호나 이메일 같은 연락처를 빼고 다시 보내 주세요.') : e;
      });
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
