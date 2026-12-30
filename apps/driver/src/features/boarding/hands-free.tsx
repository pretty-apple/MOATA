import { ApiError, Check, Failure, Note, useTask } from '@moata/shared';
import { getRecordingPermissionsAsync, requestRecordingPermissionsAsync } from 'expo-audio';
import * as SecureStore from 'expo-secure-store';
import { useEffect, useState } from 'react';
import { Platform } from 'react-native';

const KEY = 'moata-hands-free';

export async function isHandsFree() {
  if (Platform.OS !== 'android') return false;
  const saved = await SecureStore.getItemAsync(KEY).catch(() => null);
  return saved === 'on' && (await getRecordingPermissionsAsync()).granted;
}

export const forgetHandsFree = () => SecureStore.deleteItemAsync(KEY).catch(() => {});

export function HandsFree() {
  const [isOn, setOn] = useState(false);
  const { busy, error, run } = useTask();
  useEffect(() => void isHandsFree().then(setOn), []);
  if (Platform.OS !== 'android') return null;

  const change = (next: boolean) =>
    run(async () => {
      if (next && !(await requestRecordingPermissionsAsync()).granted) throw new ApiError(0, 'NO_MIC', '휴대폰 설정에서 마이크 사용을 허용해 주세요.');
      if (next) await SecureStore.setItemAsync(KEY, 'on');
      else await SecureStore.deleteItemAsync(KEY);
      setOn(next);
    });

  return (
    <>
      <Note title="운전 중에는 말로만 답하세요">
        승객이 물으면 AI가 읽어 드려요. 삐 소리가 나면 마이크가 저절로 켜지고, 말이 끝나면 꺼져요. 말한 내용은 정리해서 승객에게 바로 전하고, 소리는 저장하지 않아요.
      </Note>
      <Check label="질문이 오면 마이크를 저절로 켜도 좋아요" checked={isOn} disabled={busy} onChange={change} />
      <Failure>{error}</Failure>
    </>
  );
}
