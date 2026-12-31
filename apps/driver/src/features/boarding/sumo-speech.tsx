import { Button, Note } from '@moata/shared';
import * as Speech from 'expo-speech';
import { ExpoSpeechRecognitionModule as recognizer, useSpeechRecognitionEvent } from 'expo-speech-recognition';
import { useEffect, useRef, useState } from 'react';
import { AppState } from 'react-native';

import type { Question } from './asking';

// 연습용 DB에는 통화 공급자 키를 넣지 않는다. Android 음성 인식 결과를 같은 질문의 해당 차례에 보낸다.
export function SumoSpeech({ question, busy, send, beep }: {
  question: Question; busy: boolean; send: (words: string) => void; beep: () => void;
}) {
  const prompt = question.follow_up_question || question.speech_text || question.message;
  const [state, setState] = useState('질문을 읽고 있어요');
  const [attempt, retry] = useState(0);
  const listening = useRef(false);
  const submit = (words: string) => {
    listening.current = false;
    recognizer.abort();
    void Speech.stop();
    if (!busy && words) send(words);
  };
  useSpeechRecognitionEvent('result', e => {
    if (listening.current && e.isFinal && e.results[0]) submit(e.results[0].transcript.trim());
  });
  useSpeechRecognitionEvent('error', () => {
    if (listening.current) setState('잘 듣지 못했어요. 다시 말하거나 버튼을 눌러 주세요.');
    listening.current = false;
  });
  useEffect(() => {
    let ended = false;
    let timer: ReturnType<typeof setTimeout>;
    const start = () => {
      if (ended || AppState.currentState !== 'active') return;
      beep();
      timer = setTimeout(() => {
        if (ended || AppState.currentState !== 'active') return;
        try {
          listening.current = true;
          setState('듣고 있어요. 지금 말씀해 주세요.');
          recognizer.start({ lang: 'ko-KR', continuous: false, contextualStrings: ['승차장', '요금소', '주황색 기둥'] });
        } catch { setState('음성 인식을 쓸 수 없어요. 버튼으로 답해 주세요.'); }
      }, 350);
    };
    void recognizer.requestPermissionsAsync().then(({ granted }) => {
      if (ended) return;
      if (!granted) return setState('마이크 권한을 허용하거나 버튼으로 답해 주세요.');
      Speech.speak(prompt, { language: 'ko-KR', onDone: start, onError: start });
    }).catch(() => { if (!ended) setState('버튼으로 답해 주세요.'); });
    return () => {
      ended = true;
      clearTimeout(timer);
      listening.current = false;
      recognizer.abort();
      void Speech.stop();
    };
  }, [prompt, attempt]);
  const sample = question.turn === 1 ? '승차장에 있어요' : '요금소 앞, 주황색 기둥 옆이에요';
  return <>
    <Note title={state}>{prompt}</Note>
    <Button title="다시 말하기" disabled={busy} onPress={() => retry(n => n + 1)} />
    <Button title={sample} kind="soft" busy={busy} onPress={() => submit(sample)} />
  </>;
}
