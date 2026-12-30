import assert from 'node:assert/strict';
import { test } from 'node:test';

import { color, gradient } from './theme.ts';

const light = (hex: string) => {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const part = parseInt(hex.slice(i, i + 2), 16) / 255;
    return part <= 0.04045 ? part / 12.92 : ((part + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrast = (a: string, b: string) => {
  const [low, high] = [light(a), light(b)].sort((x, y) => x - y);
  return (high + 0.05) / (low + 0.05);
};

test('시안 3의 기준 색을 쓴다', () => {
  assert.equal(color.primary, '#6E56CF');
  assert.equal(color.ink, '#15121E');
  assert.equal(color.bad, '#CE2C31');
});

test('글자와 바탕의 대비가 4.5 이상이다', () => {
  const ends = gradient.match(/#[0-9A-F]{6}/g) ?? [];
  assert.equal(ends.length, 2);
  const pairs = [[color.primaryText, '#FFFFFF'], [color.sub, '#FFFFFF'], [color.primaryText, color.tint], [color.bad, color.badTint], [color.sub, color.canvas], ...ends.map((end) => ['#FFFFFF', end])];
  for (const [text, back] of pairs) assert.ok(contrast(text, back) >= 4.5, `${text} / ${back} = ${contrast(text, back)}`);
});
