import { Button, Failure, Field, Note, koreaTime, useIdempotencyKey, useStream, useTask } from '@moata/shared';
import { useState, useSyncExternalStore, type ReactNode } from 'react';
import { View } from 'react-native';

import { api } from '../auth/api';
import { arrivalInbox } from './arrival-received';

api.subscribe(() => arrivalInbox.keepSession(api.getSession()));

type Message = { message_id: string; sender_type?: string; body: string; sent_at: string };

type Props = { callId: string; session: number; tripId: string; driver: (right: ReactNode) => ReactNode };

export function DriverMessages({ callId, session, tripId, driver }: Props) {
  const ride = { session, callId, tripId };
  const { ask, reply } = useSyncExternalStore(arrivalInbox.subscribe, () => arrivalInbox.get(ride), () => arrivalInbox.get(ride));
  const [messages, setMessages] = useState<Message[]>([]);
  const [draft, edit] = useState('');
  const [round, next] = useState(0);
  const [open, toggle] = useState(false);
  const path = '/customer/calls/' + encodeURIComponent(callId) + '/messages';
  const request = api.inSession(session);
  const task = useTask();
  const keyFor = useIdempotencyKey();
  function add(items: Message[]) {
    setMessages(old => [...new Map([...old, ...items].map(m => [m.message_id, m])).values()]
      .sort((a, b) => Date.parse(a.sent_at) - Date.parse(b.sent_at)));
  }
  useStream('customer', api, (event) => {
    if (arrivalInbox.receive(event, ride)) return;
    const { type, data } = event;
    if (type === 'message.received' && data.call_id === callId && typeof data.body === 'string' && data.sent_at) add([data]);
  });
  function load() {
    toggle(true);
    void task.run(async () => add((await request<{ items: Message[] }>('GET', path)).items));
  }
  function send() {
    const body = { body: draft.trim() };
    if (!body.body) return;
    void task.run(async () => {
      add([await request<Message>('POST', path, { body, idempotencyKey: keyFor([path, body, round]) })]);
      next(round + 1);
      edit('');
    });
  }
  const person = open ? null : driver(<Button small kind="soft" title="메시지" label="기사님과 메시지" busy={task.busy} onPress={load} />);
  return (
    <View accessibilityLiveRegion="polite" style={{ gap: 12 }}>
      {person ?? driver(null)}
      {ask && <Note title={'함께 타는 일행이 도착 예정 시각을 물었어요 · ' + koreaTime(ask.sentAt)} />}
      {reply && <Note title={'함께 타는 일행의 도착 예정 · ' + koreaTime(reply.expectedAt)} />}
      {messages.slice(open ? 0 : -1).map(m => (
        <Note key={m.message_id} title={(m.sender_type === 'CUSTOMER' ? '나' : '기사님') + ' · ' + new Date(m.sent_at).toLocaleTimeString('ko-KR', { timeStyle: 'short' })}>
          {m.body}
        </Note>
      ))}
      {person ? null : <Button kind="soft" title={open ? '대화 새로고침' : '기사님과 메시지'} busy={task.busy} onPress={load} />}
      {open && <>
        <Failure>{task.error}</Failure>
        <Field label="기사님께 보낼 메시지" value={draft} editable={!task.busy} onChangeText={edit} placeholder="연락처는 적지 마세요" />
        <Button kind="plain" title="빠른 문구 · 승차장에 도착했어요" disabled={task.busy} onPress={() => edit('승차장에 도착했어요.')} />
        <Button title="보내기" busy={task.busy} disabled={!draft.trim()} onPress={send} />
        <Button kind="plain" title="대화 접기" onPress={() => toggle(false)} />
      </>}
    </View>
  );
}
