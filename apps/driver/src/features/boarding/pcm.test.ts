import assert from 'node:assert/strict';
import { test } from 'node:test';

import { shrink } from './pcm.ts';

const samples = (data: Uint8Array) => [...new Int16Array(data.buffer)];

test('48000Hz는 세 개씩 평균 내어 16000Hz로 줄인다', () => {
  const { data, sampleRate } = shrink([new Int16Array([3, 6, 9, -3]).buffer, new Int16Array([-6, -9, 100]).buffer], 48000, 1);
  assert.equal(sampleRate, 16000);
  assert.deepEqual(samples(data), [6, -6]);
});

test('두 채널은 하나로 합친다', () => {
  const { data, sampleRate } = shrink([new Int16Array([10, 20, -10, -20]).buffer], 16000, 2);
  assert.equal(sampleRate, 16000);
  assert.deepEqual(samples(data), [15, -15]);
});

test('서버가 받는 속도와 길이를 넘지 않는다', () => {
  for (const rate of [8000, 16000, 22050, 24000, 31999, 32000, 44100, 48000]) {
    const { data, sampleRate } = shrink([new Int16Array(rate * 16).buffer], rate, 1);
    assert.ok(sampleRate >= 8000 && sampleRate <= 32000, `${rate}`);
    assert.equal(data.byteLength, sampleRate * 15 * 2);
  }
  assert.equal(shrink([], 48000, 1).data.byteLength, 0);
});
