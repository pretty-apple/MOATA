import { Button, Check, Failure, Field, Note, useIdempotencyKey, useTask } from '@moata/shared';
import { useEffect, useState } from 'react';

import { api } from '../auth/api';

const PURPOSES = {
  FIND_VEHICLE: ['차량을 못 찾겠어요', '승차 지점에 도착했는데 차량이 보이지 않아요. 어디에 계신가요?'],
  ASK_TO_WAIT: ['조금만 기다려 주세요', '승차 지점으로 가고 있어요. 조금만 기다려 주실 수 있나요?'],
  ROAD_BLOCKED: ['길이 막혔어요', '가는 길이 막혀서 돌아가고 있어요. 차량이 계신 곳을 알려 주세요.'],
} as const;
type Purpose = keyof typeof PURPOSES;
type Contact = {
  request_id: string;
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
const asked = new Map<string, Promise<Contact>>();

export function AiCall({ callId }: { callId: string }) {
  const [purpose, setPurpose] = useState<Purpose>('FIND_VEHICLE');
  const [message, setMessage] = useState<string>(PURPOSES.FIND_VEHICLE[1]);
  const [approved, setApproved] = useState(false);
  const [contact, setContact] = useState<Contact | null>(null);
  const [round, setRound] = useState(0);
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();
  const calling = contact?.status === 'CONNECTING' || contact?.status === 'IN_CALL';

  useEffect(() => {
    if (contact ? !calling : !asked.has(callId)) return;
    let ended = false;
    let timer: ReturnType<typeof setTimeout>;
    const load = async () => {
      try {
        const requestId = contact?.request_id ?? (await asked.get(callId))?.request_id;
        const next = await api.request<Contact>('GET', `/customer/contact-requests/${requestId}`);
        if (!ended) setContact(next);
      } catch {}
      if (!ended) timer = setTimeout(load, 3000);
    };
    timer = setTimeout(load, contact ? 3000 : 0);
    return () => {
      ended = true;
      clearTimeout(timer);
    };
  }, [callId, calling, contact?.request_id]);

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
        setContact(await sending);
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

  return (
    <>
      <Note title="AI가 기사님께 대신 물어봐요">기사님 앱에서 AI가 소리로 읽어 드려요. 내 전화번호는 보이지 않아요. 전할 말을 고르고 확인해 주세요.</Note>
      {(Object.keys(PURPOSES) as Purpose[]).map((name) => (
        <Check key={name} label={PURPOSES[name][0]} checked={purpose === name} onChange={() => choose(name)} />
      ))}
      <Field
        label="전할 말" value={message} maxLength={300} multiline
        onChangeText={(next) => {
          setMessage(next);
          setApproved(false);
        }}
      />
      <Check label="이 말을 그대로 전해도 좋아요" checked={approved} onChange={setApproved} />
      <Failure>{error}</Failure>
      {contact ? <Note title={RESULT[contact.status]}>{contact.result?.summary ?? undefined}</Note> : null}
      <Button title="AI로 물어보기" busy={busy || calling} disabled={!approved || !message.trim()} onPress={call} />
    </>
  );
}
