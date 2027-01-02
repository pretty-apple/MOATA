import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createAsked, PURPOSES, type Contact, type Purpose } from './asked.ts';

const FIND = PURPOSES.FIND_VEHICLE[1];
const contact = (status: Contact['status'], over: Partial<Contact> = {}): Contact => ({ request_id: 'Q1', message: FIND, status, result: null, ...over });

async function asking(about: Purpose, answer: Contact) {
  const asked = createAsked();
  await asked.send('R1', about, async () => answer);
  return asked;
}

test('질문한 적이 없으면 보낸다', () => assert.equal(createAsked().canFind('R1', null), true));

test('진행 중이면 어떤 질문이든 보내지 않는다', async () => {
  for (const about of Object.keys(PURPOSES) as Purpose[])
    for (const status of ['CONNECTING', 'IN_CALL'] as const) assert.equal((await asking(about, contact(status))).canFind('R1', contact(status)), false);
});

test('차량 찾기의 답을 받았을 때만 다시 묻지 않는다', async () => {
  const done = contact('COMPLETED');
  assert.equal((await asking('FIND_VEHICLE', done)).canFind('R1', done), false);
  for (const about of ['ASK_TO_WAIT', 'ROAD_BLOCKED'] as const) {
    const other = contact('COMPLETED', { message: PURPOSES[about][1] });
    assert.equal((await asking(about, other)).canFind('R1', other), true);
  }
  const written = contact('COMPLETED', { message: '짐이 많아요' });
  assert.equal((await asking('FIND_VEHICLE', written)).canFind('R1', written), true);
  assert.equal((await asking('ASK_TO_WAIT', done)).canFind('R1', done), true);
});

test('답을 받지 못했거나 실패했으면 다시 보낸다', async () => {
  for (const status of ['NO_ANSWER', 'FAILED'] as const) assert.equal((await asking('FIND_VEHICLE', contact(status))).canFind('R1', contact(status)), true);
});

test('두 번 눌러도, 화면이 다시 그려지기 전에도 한 번만 보낸다', async () => {
  const asked = createAsked();
  const old = contact('NO_ANSWER', { request_id: 'Q0' });
  await asked.send('R1', 'FIND_VEHICLE', async () => old);
  let sent = 0;
  const press = (shown: Contact | null) => (asked.canFind('R1', shown) ? asked.send('R1', 'FIND_VEHICLE', async () => (sent++, contact('CONNECTING'))) : null);
  const first = press(old);
  assert.equal(press(old), null);
  await first;
  assert.equal(press(old), null);
  assert.equal(press(contact('CONNECTING')), null);
  assert.equal(sent, 1);
});

test('화면을 나갔다 오면 종류를 기억하고, 되살리는 동안에는 보내지 않는다', async () => {
  const waiting = contact('COMPLETED', { message: PURPOSES.ASK_TO_WAIT[1] });
  const asked = await asking('ASK_TO_WAIT', waiting);
  assert.deepEqual([asked.canFind('R1', null), asked.isFinding('R1')], [false, false]);
  assert.equal((await asked.get('R1'))?.request_id, 'Q1');
  assert.equal(asked.canFind('R1', waiting), true);
});

test('CONTACT_IN_PROGRESS로 실패하면 이전 질문으로 되돌리고 스스로 다시 보내지 않는다', async () => {
  const asked = createAsked();
  let sent = 0;
  const refuse = async () => {
    sent++;
    throw new Error('CONTACT_IN_PROGRESS');
  };
  await assert.rejects(asked.send('R1', 'FIND_VEHICLE', refuse));
  assert.deepEqual([asked.has('R1'), sent], [false, 1]);
  const old = contact('COMPLETED', { request_id: 'Q0' });
  await asked.send('R1', 'FIND_VEHICLE', async () => old);
  await assert.rejects(asked.send('R1', 'ASK_TO_WAIT', refuse));
  assert.equal(asked.canFind('R1', old), false);
  assert.equal(sent, 2);
});

test('배정이 바뀌면 이전 배정의 질문과 늦게 온 답이 섞이지 않는다', async () => {
  const asked = createAsked();
  let answer = (_: Contact) => {};
  const late = asked.send('R1', 'FIND_VEHICLE', () => new Promise((resolve) => (answer = resolve)));
  assert.equal(asked.canFind('R2', null), true);
  answer(contact('COMPLETED'));
  await late;
  assert.deepEqual([asked.has('R2'), asked.canFind('R2', null)], [false, true]);
});
