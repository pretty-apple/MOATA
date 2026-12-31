import { ApiError, Button, Check, Failure, Field, Heading, Icon, Note, Rows, Text, color, size, useIdempotencyKey, useStream, useTask } from '@moata/shared';
import * as Location from 'expo-location';
import { useEffect, useRef, useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';

import { api } from '../auth/api';
import { isSumo, walkingPoint } from '../ride-request/sumo';
import { StreetView } from './street-view';
import { placeOf } from './place';

const PURPOSES = {
  FIND_VEHICLE: [isSumo ? '차를 못 찾겠어요' : '차량을 못 찾겠어요', '승차 지점에 도착했는데 차량이 보이지 않아요. 어디에 계신가요?'],
  ASK_TO_WAIT: ['조금만 기다려 주세요', '승차 지점으로 가고 있어요. 조금만 기다려 주실 수 있나요?'],
  ROAD_BLOCKED: ['길이 막혔어요', '가는 길이 막혀서 돌아가고 있어요. 차량이 계신 곳을 알려 주세요.'],
} as const;
type Purpose = keyof typeof PURPOSES;
type Contact = {
  request_id: string;
  message: string;
  status: 'CONNECTING' | 'IN_CALL' | 'COMPLETED' | 'NO_ANSWER' | 'FAILED';
  result: { summary: string | null } | null;
};
const RESULT: Record<Contact['status'], string> = {
  CONNECTING: '기사님께 묻고 있어요. 2분쯤 걸릴 수 있어요',
  IN_CALL: 'AI가 기사님께 한 번 더 확인하고 있어요',
  COMPLETED: '기사님의 답이 왔어요',
  NO_ANSWER: '지금은 기사님의 답을 받지 못했어요',
  FAILED: '지금은 AI로 물어볼 수 없어요',
};
const REASON: Record<string, string> = {
  CONTACT_IN_PROGRESS: '앞에 보낸 질문에 기사님이 아직 답하지 않았어요. 잠시 뒤 다시 눌러 주세요.',
  MESSAGE_NOT_APPROVED: '전화번호나 이메일 같은 연락처는 빼고 다시 써 주세요.',
};
const [CHECK_MS, PLACE_MS, SAME_MS] = [10_000, 2000, 30_000];
const asked = new Map<string, Promise<Contact>>();

export function AiCall({ callId, ride }: { callId: string; ride: string }) {
  const [purpose, setPurpose] = useState<Purpose>('FIND_VEHICLE');
  const [message, setMessage] = useState('');
  const [isWriting, setWriting] = useState(false);
  const [isPlaceless, setPlaceless] = useState(false);
  const [approved, setApproved] = useState(false);
  const [contact, setContact] = useState<Contact | null>(null);
  const [earlier, setEarlier] = useState<Contact[]>([]);
  const [round, setRound] = useState(0);
  const check = useRef(() => {});
  const fix = useRef<Location.LocationObject | null>(null);
  const draft = useRef({ id: '', at: 0, place: null as ReturnType<typeof placeOf> });
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();
  const calling = contact?.status === 'CONNECTING' || contact?.status === 'IN_CALL';

  useEffect(() => {
    if (contact ? !calling : !asked.has(ride)) return;
    let ended = false;
    let latest = 0;
    let timer: ReturnType<typeof setTimeout>;
    const load = async () => {
      const mine = ++latest;
      clearTimeout(timer);
      try {
        const requestId = contact?.request_id ?? (await asked.get(ride))?.request_id;
        if (!requestId) return;
        const next = await api.request<Contact>('GET', `/customer/contact-requests/${requestId}`);
        if (!ended && mine === latest) setContact(next);
      } catch {}
      if (!ended && mine === latest) timer = setTimeout(load, CHECK_MS);
    };
    timer = setTimeout(load, contact ? CHECK_MS : 0);
    check.current = () => void load();
    return () => {
      ended = true;
      check.current = () => {};
      clearTimeout(timer);
    };
  }, [ride, calling, contact?.request_id]);

  useStream('customer', api, ({ type, data }) => {
    if (type === 'contact.updated' && data.request_id === contact?.request_id) check.current();
  });

  useEffect(() => {
    if (isSumo) return;
    let watching: Location.LocationSubscription | undefined;
    let ended = false;
    const watch = async () => {
      if (!(await Location.requestForegroundPermissionsAsync()).granted || ended) return;
      watching = await Location.watchPositionAsync({ accuracy: Location.Accuracy.High, timeInterval: 5000, distanceInterval: 0 }, (next) => (fix.current = next));
      if (ended) watching.remove();
    };
    watch().catch(() => {});
    return () => {
      ended = true;
      watching?.remove();
    };
  }, []);

  const findPlace = async () => {
    if (isSumo) return walkingPoint();
    const ready = placeOf(fix.current, Date.now());
    if (ready || !(await Location.getForegroundPermissionsAsync()).granted) return ready;
    const late = new Promise<null>((resolve) => setTimeout(() => resolve(null), PLACE_MS));
    return placeOf(await Promise.race([Location.getCurrentPositionAsync({ accuracy: Location.Accuracy.High }), late]), Date.now());
  };

  const isAnswered = contact?.status === 'COMPLETED';
  const call = (about: Purpose, words: string) =>
    run(async () => {
      const id = JSON.stringify([about, words, round]);
      const post = async () => {
        if (draft.current.id !== id || Date.now() - draft.current.at > SAME_MS) draft.current = { id, place: await findPlace().catch(() => null), at: Date.now() };
        const body = { purpose: about, message: words, is_approved: true, confirmed_location: draft.current.place };
        return api.request<Contact>('POST', `/customer/calls/${callId}/contact-requests`, { body, idempotencyKey: keyFor({ body, round }) });
      };
      const before = asked.get(ride);
      const sending = post();
      asked.set(ride, sending);
      try {
        const next = await sending;
        if (contact && isAnswered) setEarlier([...earlier, contact]);
        setContact(next);
        setPurpose(about);
        setPlaceless(!draft.current.place);
        setMessage('');
      } catch (e) {
        if (asked.get(ride) === sending) {
          if (before) asked.set(ride, before);
          else asked.delete(ride);
        }
        throw e instanceof ApiError && REASON[e.code] ? new ApiError(e.status, e.code, REASON[e.code]) : e;
      }
      setRound(round + 1);
      setApproved(false);
    });

  const talk = contact ? [...earlier, contact] : [];

  return (
    <>
      <Note title="AI가 기사님께 대신 물어봐요">누르면 내 위치와 함께 바로 전해요. 내 전화번호는 보이지 않아요.</Note>
      <Heading title="전달할 내용" />
      {(Object.keys(PURPOSES) as Purpose[]).map((name) => (
        <Pressable
          key={name} accessibilityRole="button" accessibilityLabel={PURPOSES[name].join('. ')} disabled={busy || calling}
          accessibilityState={{ disabled: busy || calling }} onPress={() => call(name, PURPOSES[name][1])}
          style={({ pressed }) => [styles.card, { opacity: busy || calling ? 0.45 : pressed ? 0.7 : 1 }]}>
          <View style={styles.text}>
            <Text style={styles.title}>{PURPOSES[name][0]}</Text>
            <Text style={styles.words}>{PURPOSES[name][1]}</Text>
          </View>
          <Icon name="next" size={18} tint={color.faint} />
        </Pressable>
      ))}
      <Failure>{error}</Failure>
      {talk.length ? (
        <Rows
          items={talk.flatMap((one) => [
            ['나', one.message],
            ...(one !== contact && one.result?.summary ? [['기사님', one.result.summary] as [string, string]] : []),
          ] as [string, string][])}
        />
      ) : null}
      {contact ? (
        <View accessibilityLiveRegion="polite">
          <Note title={RESULT[contact.status]}>{contact.result?.summary ? `${contact.result.summary}\nAI가 옮긴 말이라 틀릴 수 있어요.` : undefined}</Note>
        </View>
      ) : null}
      {isSumo && contact?.result?.summary && <StreetView words={contact.result.summary} />}
      {contact && isPlaceless ? <Note title="위치는 함께 보내지 못했어요">아래에서 내 위치를 따로 보낼 수 있어요.</Note> : null}
      {isWriting ? (
        <>
          {(Object.keys(PURPOSES) as Purpose[]).map((name) => (
            <Check key={name} label={PURPOSES[name][0]} checked={purpose === name} onChange={() => setPurpose(name)} />
          ))}
          <Field
            label={isAnswered ? '이어서 물어볼 말' : '전할 말'} value={message} maxLength={300} multiline
            onChangeText={(next) => {
              setMessage(next);
              setApproved(false);
            }}
          />
          <Check label="이 말을 그대로 전해도 좋아요" checked={approved} onChange={setApproved} />
          <Button title={isAnswered ? '이어서 물어보기' : '직접 쓴 말 전하기'} busy={busy || calling} disabled={!approved || !message.trim()} onPress={() => call(purpose, message.trim())} />
        </>
      ) : (
        <Button kind="plain" title={isAnswered ? '이어서 직접 물어보기' : '직접 쓰기'} onPress={() => setWriting(true)} />
      )}
    </>
  );
}

const styles = StyleSheet.create({
  card: { minHeight: 56, paddingBottom: 14, flexDirection: 'row', alignItems: 'center', gap: 12, borderBottomWidth: 1, borderBottomColor: color.line },
  text: { flex: 1, minWidth: 0, gap: 4 },
  title: { fontSize: size.body, fontWeight: '700', color: color.ink },
  words: { fontSize: size.text, lineHeight: 20, color: color.sub },
});
