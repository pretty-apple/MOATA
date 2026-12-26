import { Check, Failure, useTask } from '@moata/shared';
import * as SecureStore from 'expo-secure-store';
import { useEffect, useState } from 'react';
import { Platform, Text } from 'react-native';

type Voice = 'WOMAN' | 'MAN';

const KEY = 'moata-voice';

export async function savedVoice(): Promise<Voice> {
  const saved = Platform.OS === 'web' ? null : await SecureStore.getItemAsync(KEY).catch(() => null);
  return saved === 'MAN' ? 'MAN' : 'WOMAN';
}

export function VoiceChoice() {
  const [voice, setVoice] = useState<Voice | null>(null);
  const { busy, error, run } = useTask();
  useEffect(() => void savedVoice().then(setVoice), []);
  if (Platform.OS === 'web') return null;

  const choose = (next: Voice) =>
    run(async () => {
      await SecureStore.setItemAsync(KEY, next);
      setVoice(next);
    });

  return (
    <>
      <Text style={{ color: '#122440', fontWeight: '700' }}>질문을 읽어 줄 목소리</Text>
      <Check label="여자 목소리" checked={voice === 'WOMAN'} disabled={busy} onChange={() => choose('WOMAN')} />
      <Check label="남자 목소리" checked={voice === 'MAN'} disabled={busy} onChange={() => choose('MAN')} />
      <Failure>{error}</Failure>
    </>
  );
}
