import * as Speech from 'expo-speech';
import { useEffect, useState } from 'react';
import { AppState, Platform } from 'react-native';

import { spokenText } from './guide';

const language = Platform.OS === 'android' ? 'ko' : 'ko-KR';

export function useForeground() {
  const [foreground, setForeground] = useState(AppState.currentState !== 'background');
  useEffect(() => {
    const listener = AppState.addEventListener('change', (state) => setForeground(state !== 'background'));
    return () => listener.remove();
  }, []);
  return foreground;
}

export function useVoice(say: { text: string } | null, foreground: boolean) {
  useEffect(() => {
    Speech.stop();
    if (say) Speech.speak(spokenText(say.text), { language });
  }, [say]);
  useEffect(() => {
    if (!foreground) Speech.stop();
  }, [foreground]);
  useEffect(() => () => void Speech.stop(), []);
}
