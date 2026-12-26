import { ApiError, Button, Failure, Note, useStream, useTask } from '@moata/shared';
import { type AudioStream, requestRecordingPermissionsAsync, setAudioModeAsync, useAudioStream } from 'expo-audio';
import { Directory, File, Paths } from 'expo-file-system';
import { useFocusEffect } from 'expo-router';
import * as Speech from 'expo-speech';
import { useCallback, useRef, useState } from 'react';
import { AppState, Platform } from 'react-native';

import { api } from '../auth/api';
import { type Answered, type Live, openLive } from './live';
import { MAX_SECONDS, type Shrinker, join, shrinker } from './pcm';

type Purpose = 'FIND_VEHICLE' | 'ASK_TO_WAIT' | 'ROAD_BLOCKED';
type Question = { request_id: string; purpose: Purpose; message: string; turn: 1 | 2; follow_up_question: string | null };
type Sound = { on: boolean; pieces: Uint8Array<ArrayBuffer>[]; voice: Shrinker | null; live: Live | null };

const HERE = [['AT_PICKUP', '승차 지점에 있어요'], ['ON_THE_WAY', '가는 중이에요']];
const CHOICES: Record<Purpose, string[][]> = {
  ASK_TO_WAIT: [['WAIT', '기다릴게요'], ['CANNOT_WAIT', '못 기다려요']],
  FIND_VEHICLE: HERE,
  ROAD_BLOCKED: HERE,
};
const CHECK_MS = 10_000;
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
  const sound = useRef<Sound>({ on: false, pieces: [], voice: null, live: null });
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const focused = useRef(false);
  const loading = useRef(false);
  const loadAgain = useRef(false);
  const answered = useRef(false);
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
    say(asked.turn === 2 ? textOf(asked) : `${answered.current ? '승객이 이어서 물었어요.' : '모아타 AI예요. 승객의 말을 전해 드릴게요.'} ${asked.message}`, asked);

  const stop = () => {
    clearTimeout(timer.current);
    if (!sound.current.on) return;
    sound.current.on = false;
    mic.current?.stop();
    setRecording(false);
  };

  const drop = () => {
    if (sound.current.on) sound.current.live?.close();
    stop();
    sound.current.pieces = [];
  };

  const load = async () => {
    if (loading.current) {
      loadAgain.current = true;
      return;
    }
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
      if (loadAgain.current) {
        loadAgain.current = false;
        void load().catch(() => {});
      }
    }
  };

  useStream('driver', api, ({ type, data }) => {
    if (type === 'contact.updated' && data.call_id === callId && focused.current) void load().catch(() => {});
  });

  useFocusEffect(
    useCallback(() => {
      const quietly = () => void load().catch(() => {});
      focused.current = true;
      quietly();
      const polling = setInterval(quietly, CHECK_MS);
      const away = AppState.addEventListener('change', (state) => state === 'background' && drop());
      return () => {
        focused.current = false;
        clearInterval(polling);
        away.remove();
        drop();
        void hush();
      };
    }, [callId]),
  );

  const { stream } = useAudioStream({
    sampleRate: 16000, channels: 1, encoding: 'int16',
    onBuffer: ({ data, sampleRate, channels }) => {
      const now = sound.current;
      if (!now.on) return;
      if (!now.voice) {
        now.voice = shrinker(sampleRate, channels);
        now.live?.start(now.voice.sampleRate);
      }
      const piece = now.voice.push(data);
      if (!piece.byteLength) return;
      now.pieces.push(piece);
      now.live?.send(piece);
    },
  });
  mic.current = stream;

  const post = (asked: Question, fill: (body: FormData) => void) => {
    const body = new FormData();
    body.append('turn', String(asked.turn));
    fill(body);
    return api.request<Answered>('POST', `/driver/contact-requests/${asked.request_id}/answers`, { body });
  };

  const send = async (fromVoice: boolean, reply: () => Promise<Answered>) => {
    const mine = talk.current;
    round.current++;
    try {
      const done = await reply();
      if (done.status === 'COMPLETED') answered.current = true;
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
      await send(false, () => post(asked, (body) => body.append('choice', choice)));
    });

  const upload = async (asked: Question, data: Uint8Array<ArrayBuffer>, sampleRate: number) => {
    const file = new File(folder!, `${asked.request_id}-${asked.turn}-${Date.now()}.pcm`);
    folder!.create({ idempotent: true, intermediates: true });
    try {
      await file.write(data);
      return await post(asked, (body) => {
        body.append('sample_rate', String(sampleRate));
        body.append('audio', file as never);
      });
    } finally {
      if (file.exists) file.delete();
    }
  };

  const finish = (asked: Question) =>
    run(async () => {
      if (!sound.current.on) return;
      stop();
      const { pieces, voice, live } = sound.current;
      sound.current = { on: false, pieces: [], voice: null, live: null };
      if (!voice || !pieces.length) {
        live?.close();
        throw new ApiError(0, 'NO_SOUND', '소리가 녹음되지 않았어요. 다시 말하거나 버튼으로 답해 주세요.');
      }
      if (!folder) return;
      await send(true, async () => (await live?.finish()) ?? upload(asked, join(pieces), voice.sampleRate));
    });

  const start = (asked: Question) =>
    run(async () => {
      spoken.add(idOf(asked));
      const mine = talk.current + 1;
      await hush();
      if (!stream || !(await requestRecordingPermissionsAsync()).granted) throw new ApiError(0, 'NO_MIC', '마이크를 쓸 수 없어요. 버튼으로 답해 주세요.');
      await setAudioModeAsync({ allowsRecording: true, playsInSilentMode: true });
      if (mine !== talk.current || AppState.currentState === 'background') return;
      const live = folder && openLive(asked.request_id, asked.turn);
      sound.current = { on: true, pieces: [], voice: null, live };
      try {
        await stream.start();
      } catch {
        sound.current.on = false;
        live?.close();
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
