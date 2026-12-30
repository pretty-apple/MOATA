import * as Speech from 'expo-speech';
import { useEffect, useState } from 'react';
import { AppState, Platform } from 'react-native';

import { createSpeaker, spokenText } from './guide';
import { SEARCHING } from './trip';

const language = Platform.OS === 'android' ? 'ko' : 'ko-KR';

export function useForeground() {
  const [foreground, setForeground] = useState(AppState.currentState !== 'background');
  useEffect(() => {
    const listener = AppState.addEventListener('change', (state) => setForeground(state !== 'background'));
    return () => listener.remove();
  }, []);
  return foreground;
}

export function useVoice(say: { text: string } | null, foreground: boolean, first: { text: string } | null = null) {
  const [speaker] = useState(() => createSpeaker({
    stop: () => void Speech.stop(),
    speak: (text, onEnd) => Speech.speak(spokenText(text), { language, onDone: onEnd, onStopped: onEnd, onError: onEnd }),
  }));
  useEffect(() => speaker(say && say.text, Date.now(), say?.text === SEARCHING), [say, speaker]);
  useEffect(() => {
    if (first) speaker(first.text, Date.now(), true, true);
  }, [first, speaker]);
  useEffect(() => {
    if (!foreground) speaker(null, Date.now(), true);
  }, [foreground, speaker]);
  useEffect(() => () => speaker(null, Date.now(), true), [speaker]);
}
