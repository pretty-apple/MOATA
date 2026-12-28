import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from './api.ts';
import { respond } from './respond.ts';

const lost = () => new ApiError(0, 'NETWORK', '끊김');
const busy = () => new ApiError(503, 'DISPATCH_UNAVAILABLE', '잠시 뒤');

function script<T>(...steps: (T | Error)[]) {
  const run = async () => {
    run.count++;
    const step = steps.shift();
    if (step === undefined) throw new Error('더 부르면 안 된다');
    if (step instanceof Error) throw step;
    return step;
  };
  run.count = 0;
  return run;
}
const wait = async () => {};

test('성공하면 다시 묻지 않는다', async () => {
  const isOpen = script<boolean>();
  assert.equal(await respond({ send: script('ok'), isOpen, wait }), 'ok');
  assert.equal(isOpen.count, 0);
});

test('결과를 모르면 조회하고, 아직 응답 전일 때만 다시 보낸다', async () => {
  const send = script(lost(), busy(), 'ok');
  const isOpen = script(true, true);
  assert.equal(await respond({ send, isOpen, wait }), 'ok');
  assert.deepEqual([send.count, isOpen.count], [3, 2]);
});

test('이미 처리됐으면 다시 보내지 않는다', async () => {
  const send = script(lost());
  assert.equal(await respond({ send, isOpen: script(false), wait }), null);
  assert.equal(send.count, 1);
});

test('조회도 안 되면 조회만 되풀이한다', async () => {
  const send = script(lost());
  const isOpen = script(lost(), busy(), false);
  assert.equal(await respond({ send, isOpen, wait }), null);
  assert.deepEqual([send.count, isOpen.count], [1, 3]);
});

test('거절이 확실한 오류는 그대로 알린다', async () => {
  const send = script(new ApiError(409, 'STALE_ATTEMPT', '지난 요청'));
  await assert.rejects(respond({ send, isOpen: script<boolean>(), wait }), (e: ApiError) => e.code === 'STALE_ATTEMPT');
});

test('결과를 모르게 된 순간 바로 알린다', async () => {
  const seen: string[] = [];
  await respond({ send: script(lost(), 'ok'), isOpen: script(true), wait: async () => void seen.push('wait'), onUnsure: () => void seen.push('unsure') });
  assert.deepEqual(seen, ['unsure', 'wait']);
});
