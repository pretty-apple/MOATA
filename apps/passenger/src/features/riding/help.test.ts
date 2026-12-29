import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import { createReport, recordOpening, reportText } from './help.ts';

const HERE = { lat: 37.5, lng: 127 };

function opening(locate: () => Promise<typeof HERE | null>) {
  const sent: unknown[] = [];
  const request = (async (_: string, path: string, options: { body: unknown }) => void sent.push([path, options.body])) as never;
  return { sent, done: recordOpening({ request, callId: 'C-1', locate }) };
}

test('위치를 얻으면 좌표와 함께, 얻지 못하면 좌표 없이 한 번 기록한다', async () => {
  const path = '/customer/calls/C-1/safety-events';
  for (const [locate, body] of [[async () => HERE, HERE], [async () => null, {}], [async () => Promise.reject(new Error('꺼짐')), {}]] as const) {
    const { sent, done } = opening(locate as never);
    await done;
    assert.deepEqual(sent, [[path, body]]);
  }
});

test('위치 조회가 끝나지 않아도 3초 뒤 좌표 없이 한 번만 기록한다', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let found = (_: typeof HERE) => {};
  const { sent, done } = opening(() => new Promise((resolve) => (found = resolve)));
  t.mock.timers.tick(2999);
  await Promise.resolve();
  assert.equal(sent.length, 0);
  t.mock.timers.tick(1);
  await done;
  found(HERE);
  await Promise.resolve();
  assert.deepEqual(sent, [['/customer/calls/C-1/safety-events', {}]]);
});

function reporting() {
  const server = { keys: [] as string[], bodies: [] as unknown[], onSend: (async () => {}) as () => Promise<void> };
  let n = 0;
  const send = createReport({
    callId: 'C-1', newKey: () => `key-${++n}`,
    request: (async (_: string, __: string, { body, idempotencyKey }: { body: unknown; idempotencyKey: string }) => {
      server.keys.push(idempotencyKey);
      server.bodies.push(body);
      await server.onSend();
      return { case_id: 'case_1', case_no: 'S-071', status: 'RECEIVED', is_billing_held: false, received_at: '' };
    }) as never,
  });
  return { server, send };
}

test('응답이 끊겨 다시 보내도 같은 키를 써서 한 번만 접수된다', async () => {
  const { server, send } = reporting();
  server.onSend = async () => {
    throw new ApiError(0, 'NETWORK', '끊김');
  };
  await assert.rejects(send(' 못 만났어요 '));
  server.onSend = async () => {};
  assert.deepEqual(await send('못 만났어요'), { caseNo: 'S-071', isHeld: false });
  await send('');
  assert.deepEqual(server.keys, ['key-1', 'key-1', 'key-2']);
  assert.deepEqual(server.bodies, [{ description: '못 만났어요' }, { description: '못 만났어요' }, { description: null }]);
});

test('이미 접수한 신고면 실패가 아니라 접수됐다고 알린다', async () => {
  const { server, send } = reporting();
  server.onSend = async () => {
    throw new ApiError(409, 'REPORT_ALREADY_EXISTS', '이미');
  };
  assert.deepEqual(await send(''), { caseNo: null, isHeld: false });
  server.onSend = async () => {
    throw new ApiError(409, 'INVALID_TRIP_STATUS', '아직');
  };
  await assert.rejects(send(''));
});

test('청구를 멈췄을 때만 멈췄다고 알린다', () => {
  assert.match(reportText({ caseNo: 'S-071', isHeld: true }).note, /청구를 멈췄어요/);
  assert.doesNotMatch(reportText({ caseNo: 'S-071', isHeld: false }).note, /멈/);
  assert.match(reportText({ caseNo: 'S-071', isHeld: false }).title, /S-071/);
  assert.equal(reportText({ caseNo: null, isHeld: false }).title, '이미 접수된 신고예요');
});
