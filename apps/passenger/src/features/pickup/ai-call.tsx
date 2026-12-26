import { Button, Check, Failure, Field, Note, Rows, useIdempotencyKey, useStream, useTask } from '@moata/shared';
import { useEffect, useRef, useState } from 'react';

import { api } from '../auth/api';

const PURPOSES = {
  FIND_VEHICLE: ['차량을 못 찾겠어요', '승차 지점에 도착했는데 차량이 보이지 않아요. 어디에 계신가요?'],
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
  NO_ANSWER: '기사님이 답하지 않았어요',
  FAILED: '지금은 AI로 물어볼 수 없어요',
};
const CHECK_MS = 10_000;
const asked = new Map<string, Promise<Contact>>();
const earlier = new Map<string, Contact[]>();

export function AiCall({ callId }: { callId: string }) {
  const [purpose, setPurpose] = useState<Purpose>('FIND_VEHICLE');
  const [message, setMessage] = useState<string>(PURPOSES.FIND_VEHICLE[1]);
  const [approved, setApproved] = useState(false);
  const [contact, setContact] = useState<Contact | null>(null);
  const [round, setRound] = useState(0);
  const check = useRef(() => {});
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();
  const calling = contact?.status === 'CONNECTING' || contact?.status === 'IN_CALL';

  useEffect(() => {
    if (contact ? !calling : !asked.has(callId)) return;
    let ended = false;
    let latest = 0;
    let timer: ReturnType<typeof setTimeout>;
    const load = async () => {
      const mine = ++latest;
      clearTimeout(timer);
      try {
        const requestId = contact?.request_id ?? (await asked.get(callId))?.request_id;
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
  }, [callId, calling, contact?.request_id]);

  useStream('customer', api, ({ type, data }) => {
    if (type === 'contact.updated' && data.request_id === contact?.request_id) check.current();
  });

  const isAnswered = contact?.status === 'COMPLETED';
  useEffect(() => {
    if (isAnswered) setMessage((now) => (now.trim() === contact?.message ? '' : now));
  }, [isAnswered, contact?.request_id]);

  const choose = (next: Purpose) => {
    setPurpose(next);
    setMessage(PURPOSES[next][1]);
    setApproved(false);
  };
  const call = () =>
    run(async () => {
      const body = { purpose, message: message.trim(), is_approved: approved };
      const before = asked.get(callId);
      const sending = api.request<Contact>('POST', `/customer/calls/${callId}/contact-requests`, { body, idempotencyKey: keyFor({ body, round }) });
      asked.set(callId, sending);
      try {
        const next = await sending;
        if (contact && isAnswered) earlier.set(callId, [...(earlier.get(callId) ?? []), contact]);
        setContact(next);
      } catch (e) {
        if (asked.get(callId) === sending) {
          if (before) asked.set(callId, before);
          else asked.delete(callId);
        }
        throw e;
      }
      setRound(round + 1);
      setApproved(false);
    });

  const talk = [...(earlier.get(callId) ?? []), ...(contact ? [contact] : [])];

  return (
    <>
      <Note title="AI가 기사님께 대신 물어봐요">기사님 앱에서 AI가 소리로 읽어 드려요. 내 전화번호는 보이지 않아요. 전할 말을 고르고 확인해 주세요.</Note>
      {(Object.keys(PURPOSES) as Purpose[]).map((name) => (
        <Check key={name} label={PURPOSES[name][0]} checked={purpose === name} onChange={() => choose(name)} />
      ))}
      <Field
        label={isAnswered ? '이어서 물어볼 말' : '전할 말'} value={message} maxLength={300} multiline
        onChangeText={(next) => {
          setMessage(next);
          setApproved(false);
        }}
      />
      <Check label="이 말을 그대로 전해도 좋아요" checked={approved} onChange={setApproved} />
      <Failure>{error}</Failure>
      {talk.length ? (
        <Rows
          items={talk.flatMap((one) => [
            ['나', one.message],
            ...(one !== contact && one.result?.summary ? [['기사님', one.result.summary] as [string, string]] : []),
          ] as [string, string][])}
        />
      ) : null}
      {contact ? <Note title={RESULT[contact.status]}>{contact.result?.summary ?? undefined}</Note> : null}
      <Button title={isAnswered ? '이어서 물어보기' : 'AI로 물어보기'} busy={busy || calling} disabled={!approved || !message.trim()} onPress={call} />
    </>
  );
}
