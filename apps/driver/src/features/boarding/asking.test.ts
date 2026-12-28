import assert from 'node:assert/strict';
import { test } from 'node:test';

import { type Question, type Ways, ask, tell } from './asking.ts';

const question: Question = {
  request_id: 'a', call_id: 'c', purpose: 'ASK_TO_WAIT', message: '조금만 기다려 주실 수 있나요?', turn: 1,
  follow_up_question: null, location: null, location_message: '승객은 승차장 근처예요.', speech_text: '질문',
};

function phone(change: Partial<Ways> = {}, rounds = 60) {
  const log: string[] = [];
  let left = rounds;
  const ways: Ways = {
    isWanted: () => left > 0,
    isReady: () => true,
    isSpeaking: async () => false,
    sleep: async () => void left--,
    speak: async () => (log.push('말함'), 'done'),
    listen: async () => (log.push('들음'), 'answered'),
    ...change,
  };
  return { ways, log };
}
const each = <T>(...values: T[]) => async () => (values.length > 1 ? values.shift()! : values[0]);

test('질문을 읽고 바로 듣는다', async () => {
  const { ways, log } = phone();
  assert.equal(await ask(question, true, ways), 'answered');
  assert.deepEqual(log, ['말함', '들음']);
});

test('자동 듣기를 끄면 읽기만 한다', async () => {
  const { ways, log } = phone();
  assert.equal(await ask(question, false, ways), 'read');
  assert.deepEqual(log, ['말함']);
});

test('길 안내가 말하는 동안과 앱이 뒤에 있는 동안 기다린다', async () => {
  for (const change of [{ isSpeaking: async () => true }, { isReady: () => false }]) {
    const { ways, log } = phone(change);
    assert.equal(await ask(question, true, ways), 'gone');
    assert.deepEqual(log, []);
  }
  const { ways, log } = phone({ isSpeaking: each(true, false, true, false) });
  assert.equal(await ask(question, true, ways), 'answered');
  assert.deepEqual(log, ['말함', '들음']);
});

test('길 안내에 끊기면 처음부터 다시 묻고 횟수로 세지 않는다', async () => {
  const cut = phone({ speak: each<'cut' | 'done'>('cut', 'cut', 'cut', 'done') });
  assert.equal(await ask(question, true, cut.ways), 'answered');
  assert.deepEqual(cut.log, ['들음']);
  const talk = phone({ listen: each<'cut' | 'answered'>('cut', 'cut', 'cut', 'answered') });
  assert.equal(await ask({ ...question, turn: 2 }, true, talk.ways), 'answered');
  assert.deepEqual(talk.log, ['말함', '말함', '말함', '말함']);
});

test('듣기에 실패하면 한 번만 다시 묻고 두 번째 물음에서는 멈춘다', async () => {
  for (const [turn, times] of [[1, 2], [2, 1]] as const) {
    const { ways, log } = phone({ listen: async () => 'failed' });
    assert.equal(await ask({ ...question, turn }, true, ways), 'failed');
    assert.equal(log.length, times);
  }
});

test('전달 결과를 읽다가 끊기면 조용해진 뒤 다시 읽는다', async () => {
  const { ways, log } = phone({ isSpeaking: each(false, false, true, false) });
  const speak = each<'cut' | 'done'>('cut', 'done');
  await tell(ways, async () => (log.push('말함'), speak()));
  assert.deepEqual(log, ['말함', '말함']);
});

test('전달 결과는 소리를 못 내면 한 번만, 때가 지나면 읽지 않는다', async () => {
  const broken = phone();
  await tell(broken.ways, async () => (broken.log.push('말함'), 'broken'));
  assert.deepEqual(broken.log, ['말함']);
  const late = phone({ isSpeaking: async () => true });
  await tell(late.ways, async () => (late.log.push('말함'), 'done'));
  assert.deepEqual(late.log, []);
});

test('소리를 못 내면 멈추고, 질문이 사라지면 듣지 않는다', async () => {
  assert.equal(await ask(question, true, phone({ speak: async () => 'broken' }).ways), 'failed');
  let wanted = true;
  const { ways, log } = phone({ isWanted: () => wanted, speak: async () => ((wanted = false), 'done') });
  assert.equal(await ask(question, true, ways), 'gone');
  assert.deepEqual(log, []);
});
