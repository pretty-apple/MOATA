import assert from 'node:assert/strict';
import { test } from 'node:test';

import { join, shrinker } from './pcm.ts';

const samples = (data: Uint8Array) => [...new Int16Array(data.buffer)];
const pcm = (...values: number[]) => new Int16Array(values).buffer;

test('48000Hz는 세 개씩 평균 내어 16000Hz로 줄이고, 남은 소리는 다음 조각에 잇는다', () => {
  const voice = shrinker(48000, 1);
  assert.equal(voice.sampleRate, 16000);
  assert.deepEqual(samples(voice.push(pcm(3, 6, 9, -3))), [6]);
  assert.deepEqual(samples(voice.push(pcm(-6, -9, 100))), [-6]);
  assert.deepEqual(samples(voice.push(pcm(100))), []);
  assert.deepEqual(samples(voice.push(pcm(100))), [100]);
});

test('두 채널은 하나로 합친다', () => {
  assert.deepEqual(samples(shrinker(16000, 2).push(pcm(10, 20, -10, -20))), [15, -15]);
});

test('나눠 보낸 소리를 이으면 한 번에 줄인 소리와 같다', () => {
  const all = Array.from({ length: 1000 }, (_, i) => i * 7 - 3000);
  const whole = shrinker(44100, 1).push(pcm(...all));
  const parts = shrinker(44100, 1);
  assert.deepEqual(samples(join([all.slice(0, 101), all.slice(101, 640), all.slice(640)].map((part) => parts.push(pcm(...part))))), samples(whole));
});

test('서버가 받는 속도와 길이를 넘지 않는다', () => {
  for (const rate of [8000, 16000, 22050, 24000, 31999, 32000, 44100, 48000]) {
    const voice = shrinker(rate, 1);
    const pieces = Array.from({ length: 16 }, () => voice.push(new Int16Array(rate).buffer));
    assert.ok(voice.sampleRate >= 8000 && voice.sampleRate <= 32000, `${rate}`);
    assert.equal(join(pieces).byteLength, voice.sampleRate * 15 * 2);
  }
  assert.equal(join([]).byteLength, 0);
});
