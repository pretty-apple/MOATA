import assert from 'node:assert/strict';
import { test } from 'node:test';

import { moveOf } from './main-bar-move.ts';

const roots = ['/', '/me/trips', '/me'];

test('지금 보는 메뉴를 누르면 움직이지 않는다', () => {
  assert.equal(moveOf('/me', '/me', roots), 'none');
});

test('홈으로는 쌓인 화면을 닫고 돌아간다', () => {
  assert.equal(moveOf('/calls/a/ride', '/', roots), 'dismissTo');
});

test('메뉴에서 다른 메뉴로는 같은 화면을 두 번 쌓지 않게 돌아가거나 바꾼다', () => {
  assert.equal(moveOf('/me', '/me/trips', roots), 'dismissTo');
  assert.equal(moveOf('/me/trips', '/me', roots), 'dismissTo');
});

test('홈이나 메뉴가 아닌 화면에서는 뒤로 갈 수 있게 쌓는다', () => {
  assert.equal(moveOf('/calls/a/ride', '/me', roots), 'push');
  assert.equal(moveOf('/', '/me', roots), 'push');
});
