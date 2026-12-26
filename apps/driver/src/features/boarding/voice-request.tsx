import { ApiError, Button, Failure, Note, useStream, useTask } from '@moata/shared';
import { type AudioStream, requestRecordingPermissionsAsync, setAudioModeAsync, useAudioPlayer, useAudioStream } from 'expo-audio';
import { Directory, File, Paths } from 'expo-file-system';
import * as Speech from 'expo-speech';
import { useEffect, useRef, useState } from 'react';
import { AppState, Platform, StyleSheet } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { api } from '../auth/api';
import { LOOK_MS, type Purpose, type Question, ask, questionWords, toldWords, waitForCalm } from './asking';
import { forgetHandsFree, isHandsFree } from './hands-free';
import { type Answered, type Live, openLive } from './live';
import { openMap } from './passenger-locations';
import { MAX_SECONDS, type Shrinker, join, shrinker } from './pcm';

type Sound = { on: boolean; pieces: Uint8Array<ArrayBuffer>[]; voice: Shrinker | null; live: Live | null };
type Stage = 'idle' | 'listening' | 'sending';

const HERE = [['AT_PICKUP', '승차 지점에 있어요'], ['ON_THE_WAY', '가는 중이에요']];
const CHOICES: Record<Purpose, string[][]> = {
  ASK_TO_WAIT: [['WAIT', '기다릴게요'], ['CANNOT_WAIT', '못 기다려요']],
  FIND_VEHICLE: HERE,
  ROAD_BLOCKED: HERE,
};
const [CHECK_MS, BEEP_MS, LISTEN_MS, TELL_MS, SHOW_MS] = [20_000, 300, 25_000, 10_000, 10_000];
const ANDROID = Platform.OS === 'android';
const folder = Platform.OS === 'web' ? null : new Directory(Paths.cache, 'voice');
if (folder?.exists) folder.delete();

const idOf = (question: Question | null) => question && `${question.request_id}/${question.turn}`;
const silence = (): Sound => ({ on: false, pieces: [], voice: null, live: null });
const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));
const isReady = () => AppState.currentState === 'active';
const noMic = () => new ApiError(0, 'NO_MIC', '마이크를 쓸 수 없어요. 버튼으로 답해 주세요.');

export function VoiceRequest() {
  const [question, setQuestion] = useState<Question | null>(null);
  const [stage, setStage] = useState<Stage>('idle');
  const [isOpen, setOpen] = useState(false);
  const [talking, setTalking] = useState(false);
  const [told, setTold] = useState('');
  const { busy, error, run } = useTask();
  const beep = useAudioPlayer(require('../../../assets/beep.wav'));
  const mic = useRef<AudioStream | null>(null);
  const sound = useRef(silence());
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const current = useRef<Question | null>(null);
  const lastCallId = useRef<string | null>(null);
  const round = useRef(0);
  const speaking = useRef(false);
  const locked = useRef(false);
  const gone = useRef(false);
  const loading = useRef(false);
  const loadAgain = useRef(false);

  const hush = async () => {
    if (speaking.current) await Speech.stop().catch(() => {});
  };

  const speak = async (words: string, isWanted: () => boolean) => {
    await setAudioModeAsync({ allowsRecording: false, playsInSilentMode: true });
    if (ANDROID) await Speech.getAvailableVoicesAsync();
    if (!isWanted()) return 'cut';
    return new Promise<'done' | 'cut' | 'broken'>((resolve) => {
      const end = (how: 'done' | 'cut' | 'broken') => () => {
        speaking.current = false;
        resolve(how);
      };
      speaking.current = true;
      Speech.speak(words, { language: ANDROID ? 'ko' : 'ko-KR', onDone: end('done'), onStopped: end('cut'), onError: end('broken') });
    });
  };

  const take = () => {
    clearTimeout(timer.current);
    const got = sound.current;
    sound.current = silence();
    if (got.on) mic.current?.stop();
    setTalking(false);
    return got;
  };
  const drop = () => take().live?.close();

  const dropMine = (live: Live | null) => {
    if (live && sound.current.live === live) drop();
  };

  const record = async (asked: Question, isAuto: boolean, isWanted: () => boolean) => {
    if (!mic.current || !folder) throw noMic();
    await setAudioModeAsync({ allowsRecording: true, playsInSilentMode: true });
    if (!isWanted() || !isReady()) return null;
    const live = openLive(asked.request_id, asked.turn, isAuto);
    sound.current = { on: true, pieces: [], voice: null, live };
    try {
      await mic.current.start();
    } catch {
      dropMine(live);
      throw noMic();
    }
    if (!sound.current.on) mic.current.stop();
    return sound.current.live === live ? live : null;
  };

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

  const leave = () => {
    round.current++;
    current.current = null;
    setQuestion(null);
  };

  const send = async (asked: Question, isSpoken: boolean, reply: () => Promise<Answered>) => {
    locked.current = true;
    setStage('sending');
    try {
      const done = await reply();
      if (gone.current) return;
      lastCallId.current = asked.call_id;
      leave();
      if (done.status === 'IN_CALL') return;
      const words = toldWords(done.summary);
      setTold(words);
      if (!isSpoken) return;
      const until = Date.now() + TELL_MS;
      const mine = round.current;
      const isWanted = () => mine === round.current && Date.now() < until;
      await waitForCalm({ isWanted, isReady, isSpeaking: Speech.isSpeakingAsync, sleep });
      await speak(words, isWanted);
    } catch (e) {
      if (e instanceof ApiError && e.code === 'CONTACT_ALREADY_ENDED' && !gone.current) {
        leave();
        setTold('이미 끝난 질문이에요.');
      }
      throw e;
    } finally {
      locked.current = false;
      setStage('idle');
      void load().catch(() => {});
    }
  };

  const sendVoice = (asked: Question) => {
    const { pieces, voice, live } = take();
    if (!voice || !pieces.length) {
      live?.close();
      throw new ApiError(0, 'NO_SOUND', '소리가 녹음되지 않았어요. 다시 말하거나 버튼으로 답해 주세요.');
    }
    return send(asked, true, async () => (await live?.finish()) ?? upload(asked, join(pieces), voice.sampleRate));
  };

  const isCut = async (live: Live) => sound.current.live !== live || !isReady() || (await Speech.isSpeakingAsync());

  const watch = async (live: Live) => {
    while (!(await isCut(live))) await sleep(LOOK_MS);
    return 'cut' as const;
  };

  const listen = async (asked: Question, isWanted: () => boolean) => {
    if (!(await isHandsFree())) return 'failed';
    beep.seekTo(0);
    beep.play();
    await sleep(BEEP_MS);
    let live: Live | null = null;
    try {
      live = await record(asked, true, isWanted);
      if (!live) return 'cut';
      setStage('listening');
      const how = await Promise.race([live.heard, watch(live), sleep(LISTEN_MS).then(() => false)]);
      if (how === 'cut' || (await isCut(live)) || !isWanted()) return 'cut';
      if (how) {
        await sendVoice(asked);
        return 'answered';
      }
      void load().catch(() => {});
      return 'failed';
    } catch {
      return 'failed';
    } finally {
      dropMine(live);
      if (isWanted()) setStage('idle');
    }
  };

  const begin = async (next: Question | null) => {
    leave();
    const mine = round.current;
    const isWanted = () => mine === round.current;
    current.current = next;
    setQuestion(next);
    await hush();
    if (!next || !isWanted()) return;
    setOpen(false);
    setTold('');
    const isAuto = await isHandsFree();
    const result = await ask(next, questionWords(next, lastCallId.current), isAuto, {
      isWanted, isReady, isSpeaking: Speech.isSpeakingAsync, sleep, speak: (words) => speak(words, isWanted).catch(() => 'broken'), listen: () => listen(next, isWanted),
    });
    if (result !== 'failed' || !isWanted()) return;
    setOpen(true);
    if (isAuto) await speak('답을 전하지 못했어요. 차를 세운 뒤에 버튼으로 답해 주세요.', isWanted);
  };

  const load = async () => {
    if (gone.current) return;
    if (loading.current) {
      loadAgain.current = true;
      return;
    }
    loading.current = true;
    const at = round.current;
    try {
      const { items } = await api.request<{ items: Question[] }>('GET', '/driver/contact-requests');
      if (gone.current || locked.current || sound.current.on) return;
      if (at !== round.current) {
        loadAgain.current = true;
        return;
      }
      const now = current.current;
      const next = items.find((one) => idOf(one) === idOf(now)) ?? items[0] ?? null;
      if (idOf(next) !== idOf(now)) void begin(next).catch(() => {});
    } finally {
      loading.current = false;
      if (loadAgain.current) {
        loadAgain.current = false;
        void load().catch(() => {});
      }
    }
  };

  useStream('driver', api, ({ type }) => {
    if (type === 'contact.updated' || type === 'boarding.updated') void load().catch(() => {});
  });

  useEffect(() => {
    const quietly = () => {
      if (isReady()) void load().catch(() => {});
    };
    gone.current = false;
    quietly();
    const polling = setInterval(quietly, CHECK_MS);
    const away = AppState.addEventListener('change', (state) => {
      if (state === 'active') return quietly();
      drop();
      void hush();
    });
    return () => {
      clearInterval(polling);
      away.remove();
      gone.current = true;
      round.current++;
      drop();
      void hush();
      if (!api.getTokens()) void forgetHandsFree();
    };
  }, []);

  useEffect(() => {
    if (!told) return;
    const hiding = setTimeout(() => setTold(''), SHOW_MS);
    return () => clearTimeout(hiding);
  }, [told]);

  const takeOver = async () => {
    const mine = ++round.current;
    drop();
    setStage('idle');
    await hush();
    return () => mine === round.current;
  };

  const choose = (asked: Question, choice: string) =>
    run(async () => {
      await takeOver();
      await send(asked, false, () => post(asked, (body) => body.append('choice', choice)));
    });

  const finish = (asked: Question) =>
    run(async () => {
      const { on, live } = sound.current;
      if (!on || !live) return;
      if (await isCut(live)) {
        dropMine(live);
        throw new ApiError(0, 'CUT', '다른 소리와 겹쳐서 보내지 않았어요. 다시 말해 주세요.');
      }
      await sendVoice(asked);
    });

  const start = (asked: Question) =>
    run(async () => {
      const isWanted = await takeOver();
      if (!(await requestRecordingPermissionsAsync()).granted) throw noMic();
      const live = await record(asked, false, isWanted);
      if (!live) return;
      setTalking(true);
      timer.current = setTimeout(() => void finish(asked), MAX_SECONDS * 1000);
      void watch(live).catch(() => {}).then(() => dropMine(live));
    });

  const readAgain = (asked: Question) =>
    run(async () => {
      const isWanted = await takeOver();
      void speak(questionWords(asked, lastCallId.current), isWanted).catch(() => {});
    });

  if (!question && !told) return null;
  const isSending = busy || stage === 'sending';
  return (
    <SafeAreaView edges={['bottom']} style={styles.card}>
      {question ? (
        <>
          <Note
            title={stage === 'listening' ? '듣고 있어요. 지금 말씀해 주세요' : stage === 'sending' ? '승객에게 전하고 있어요' : question.turn === 2 ? 'AI가 한 번 더 물어봐요' : '승객이 물었어요'}>
            {question.turn === 2 && question.follow_up_question ? question.follow_up_question : `${question.message}\n${question.location_message}`}
          </Note>
          {talking ? <Button title="다 말했어요" busy={isSending} onPress={() => finish(question)} /> : null}
          {!isOpen && !talking ? <Button kind="soft" title="버튼으로 답하기" disabled={isSending} onPress={() => setOpen(true)} /> : null}
          {isOpen && !talking ? (
            <>
              <Note title="차를 세운 뒤에 눌러 주세요">{`음성은 답을 정리할 때만 쓰고 저장하지 않아요. ${MAX_SECONDS}초까지 말할 수 있어요.`}</Note>
              <Button title="말로 답하기" busy={isSending} onPress={() => start(question)} />
              {CHOICES[question.purpose].map(([choice, title]) => (
                <Button key={choice} kind="soft" title={title} disabled={isSending} onPress={() => choose(question, choice)} />
              ))}
              {question.location ? <Button kind="plain" title="지도에서 보기" onPress={() => void openMap(question.location!).catch(() => {})} /> : null}
              <Button kind="plain" title="다시 듣기" disabled={isSending} onPress={() => readAgain(question)} />
            </>
          ) : null}
          <Failure>{error}</Failure>
        </>
      ) : (
        <Note title={told} />
      )}
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  card: { padding: 12, gap: 8, backgroundColor: '#ffffff', borderTopWidth: 1, borderTopColor: '#dbe3ee' },
});
