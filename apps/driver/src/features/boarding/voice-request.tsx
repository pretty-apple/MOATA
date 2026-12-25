import { ApiError, Button, Failure, Note, useTask } from '@moata/shared';
import { type AudioStream, requestRecordingPermissionsAsync, setAudioModeAsync, useAudioStream } from 'expo-audio';
import { Directory, File, Paths } from 'expo-file-system';
import { useFocusEffect } from 'expo-router';
import * as Speech from 'expo-speech';
import { useCallback, useRef, useState } from 'react';
import { AppState, Platform } from 'react-native';

import { api } from '../auth/api';
import { MAX_SECONDS, shrink } from './pcm';

type Purpose = 'FIND_VEHICLE' | 'ASK_TO_WAIT' | 'ROAD_BLOCKED';
type Question = { request_id: string; purpose: Purpose; message: string; turn: 1 | 2; follow_up_question: string | null };
type Answered = { status: 'IN_CALL' | 'COMPLETED'; summary: string | null };

const HERE = [['AT_PICKUP', '승차 지점에 있어요'], ['ON_THE_WAY', '가는 중이에요']];
const CHOICES: Record<Purpose, string[][]> = {
  ASK_TO_WAIT: [['WAIT', '기다릴게요'], ['CANNOT_WAIT', '못 기다려요']],
  FIND_VEHICLE: HERE,
  ROAD_BLOCKED: HERE,
};
const ANDROID = Platform.OS === 'android';
const spoken = new Set<string>();
const folder = Platform.OS === 'web' ? null : new Directory(Paths.cache, 'voice');
if (folder?.exists) folder.delete();

const idOf = (question: Question) => `${question.request_id}/${question.turn}`;
const textOf = (question: Question) => question.follow_up_question ?? question.message;

export function VoiceRequest({ callId }: { callId: string }) {
  const [question, setQuestion] = useState<Question | null>(null);
  const [sent, setSent] = useState('');
  const [recording, setRecording] = useState(false);
  const { busy, error, run } = useTask();
  const mic = useRef<AudioStream | null>(null);
  const sound = useRef({ on: false, chunks: [] as ArrayBuffer[], sampleRate: 0, channels: 1 });
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const focused = useRef(false);
  const loading = useRef(false);
  const talk = useRef(0);
  const round = useRef(0);

  const hush = async () => {
    talk.current++;
    await Speech.stop().catch(() => {});
  };

  const say = async (words: string, asked?: Question) => {
    const mine = talk.current + 1;
    await hush();
    await setAudioModeAsync({ allowsRecording: false, playsInSilentMode: true });
    if (ANDROID) await Speech.getAvailableVoicesAsync();
    if (mine !== talk.current) return;
    if (asked) spoken.add(idOf(asked));
    Speech.speak(words, { language: ANDROID ? 'ko' : 'ko-KR' });
  };

  const read = (asked: Question) =>
    say(asked.turn === 1 ? `모아타 AI예요. 승객의 말을 전해 드릴게요. ${asked.message}` : textOf(asked), asked);

  const stop = () => {
    clearTimeout(timer.current);
    if (!sound.current.on) return;
    sound.current.on = false;
    mic.current?.stop();
    setRecording(false);
  };

  const load = async () => {
    if (loading.current) return;
    loading.current = true;
    try {
      const at = round.current;
      const { items } = await api.request<{ items: Question[] }>('GET', `/driver/calls/${callId}/contact-requests`);
      if (at !== round.current || !focused.current || sound.current.on) return;
      const next = items[0] ?? null;
      setQuestion(next);
      if (next) setSent('');
      if (next && !spoken.has(idOf(next))) void read(next).catch(() => {});
    } finally {
      loading.current = false;
    }
  };

  useFocusEffect(
    useCallback(() => {
      const quietly = () => void load().catch(() => {});
      focused.current = true;
      quietly();
      const polling = setInterval(quietly, 3000);
      const away = AppState.addEventListener('change', (state) => state === 'background' && stop());
      return () => {
        focused.current = false;
        clearInterval(polling);
        away.remove();
        stop();
        void hush();
      };
    }, [callId]),
  );

  const { stream } = useAudioStream({
    sampleRate: 16000, channels: 1, encoding: 'int16',
    onBuffer: ({ data, sampleRate, channels }) => {
      if (!sound.current.on) return;
      sound.current.chunks.push(data.slice(0));
      Object.assign(sound.current, { sampleRate, channels });
    },
  });
  mic.current = stream;

  const send = async (asked: Question, fromVoice: boolean, fill: (body: FormData) => void) => {
    const body = new FormData();
    body.append('turn', String(asked.turn));
    fill(body);
    const mine = talk.current;
    round.current++;
    try {
      const done = await api.request<Answered>('POST', `/driver/contact-requests/${asked.request_id}/answers`, { body });
      setQuestion(null);
      setSent(done.summary ?? '');
      if (done.summary && fromVoice && focused.current && mine === talk.current) void say(`승객에게 이렇게 전했어요. ${done.summary}`).catch(() => {});
    } catch (e) {
      if (e instanceof ApiError && e.code === 'CONTACT_ALREADY_ENDED') setQuestion(null);
      throw e;
    } finally {
      round.current++;
    }
    await load().catch(() => {});
  };

  const choose = (asked: Question, choice: string) =>
    run(async () => {
      spoken.add(idOf(asked));
      await hush();
      await send(asked, false, (body) => body.append('choice', choice));
    });

  const finish = (asked: Question) =>
    run(async () => {
      if (!sound.current.on) return;
      stop();
      const { data, sampleRate } = shrink(sound.current.chunks, sound.current.sampleRate, sound.current.channels);
      sound.current.chunks = [];
      if (!data.byteLength) throw new ApiError(0, 'NO_SOUND', '소리가 녹음되지 않았어요. 다시 말하거나 버튼으로 답해 주세요.');
      if (!folder) return;
      folder.create({ idempotent: true, intermediates: true });
      const file = new File(folder, `${asked.request_id}-${asked.turn}-${Date.now()}.pcm`);
      try {
        await file.write(data);
        await send(asked, true, (body) => {
          body.append('sample_rate', String(sampleRate));
          body.append('audio', file as never);
        });
      } finally {
        if (file.exists) file.delete();
      }
    });

  const start = (asked: Question) =>
    run(async () => {
      spoken.add(idOf(asked));
      const mine = talk.current + 1;
      await hush();
      if (!stream || !(await requestRecordingPermissionsAsync()).granted) throw new ApiError(0, 'NO_MIC', '마이크를 쓸 수 없어요. 버튼으로 답해 주세요.');
      await setAudioModeAsync({ allowsRecording: true, playsInSilentMode: true });
      if (mine !== talk.current || AppState.currentState === 'background') return;
      sound.current = { on: true, chunks: [], sampleRate: 0, channels: 1 };
      try {
        await stream.start();
      } catch {
        sound.current.on = false;
        throw new ApiError(0, 'NO_MIC', '마이크를 쓸 수 없어요. 버튼으로 답해 주세요.');
      }
      if (!sound.current.on) {
        stream.stop();
        return;
      }
      setRecording(true);
      timer.current = setTimeout(() => void finish(asked), MAX_SECONDS * 1000);
    });

  if (!question) {
    return (
      <>
        {sent ? <Note title="승객에게 이렇게 전했어요">{sent}</Note> : null}
        <Failure>{error}</Failure>
      </>
    );
  }
  return (
    <>
      <Note title={question.turn === 1 ? '승객이 AI로 물어봤어요' : 'AI가 한 번 더 물어봐요'}>{textOf(question)}</Note>
      <Note title="차를 세운 뒤에 답해 주세요">{`음성은 답을 정리할 때만 쓰고 저장하지 않아요. ${MAX_SECONDS}초까지 말할 수 있어요.`}</Note>
      {recording ? (
        <Button title="다 말했어요" busy={busy} onPress={() => finish(question)} />
      ) : (
        <>
          <Button title="말로 답하기" busy={busy} onPress={() => start(question)} />
          {CHOICES[question.purpose].map(([choice, title]) => (
            <Button key={choice} kind="soft" title={title} disabled={busy} onPress={() => choose(question, choice)} />
          ))}
          <Button kind="plain" title="다시 듣기" disabled={busy} onPress={() => void read(question).catch(() => {})} />
        </>
      )}
      <Failure>{error}</Failure>
    </>
  );
}
