import assert from 'node:assert/strict';
import { test } from 'node:test';

import { birthInput, digits, isoDate, isOldEnough, passwordHint, phoneInput, koreaTime } from './format.ts';

test('휴대폰 번호는 숫자만 남기고 띄어 보여 준다', () => {
  assert.equal(digits('010-1234 5678'), '01012345678');
  assert.equal(phoneInput('010'), '010');
  assert.equal(phoneInput('0101234'), '010 1234');
  assert.equal(phoneInput('010-1234-56789'), '010 1234 5678');
  assert.equal(phoneInput('+82 10-1234-5678'), '010 1234 5678');
  assert.equal(phoneInput('+82 010-1234-5678'), '010 1234 5678');
  assert.equal([...'+82 010-1234-5678'].reduce((typed, next) => phoneInput(typed + next), ''), '010 1234 5678');
});

test('생년월일은 있는 날짜만 받는다', () => {
  assert.equal(birthInput('20010315'), '2001. 03. 15');
  assert.equal(birthInput('200103'), '2001. 03');
  assert.equal(isoDate('2001. 03. 15'), '2001-03-15');
  assert.equal(isoDate('2000. 02. 29'), '2000-02-29');
  for (const wrong of ['2001. 02. 29', '2001. 13. 01', '2001. 03', '', '0001. 01. 01', '2999. 01. 01']) assert.equal(isoDate(wrong), null);
});

test('만 14세부터 가입할 수 있다', () => {
  const today = new Date('2026-12-24T03:00:00Z');
  assert.equal(isOldEnough('2012-12-24', today), true);
  assert.equal(isOldEnough('2012-12-25', today), false);
});

test('쉬운 비밀번호를 알려 준다', () => {
  assert.equal(passwordHint(''), '');
  assert.equal(passwordHint('short'), '8자 이상 써 주세요.');
  for (const weak of ['12345678', 'Qwer1234', 'aaaaaaaa', 'moa_user99', '01012345678!', '010-1234-5678!']) assert.match(passwordHint(weak, 'moa_user', '01012345678'), /쉽게/);
  assert.equal(passwordHint('correct-horse-1', '', '01012345678'), '');
});

test('시각은 기기 지역과 상관없이 한국 시각으로 보여 준다', () => {
  assert.equal(koreaTime('2026-12-24T13:15:00Z'), '22:15');
  assert.equal(koreaTime('2026-12-24T15:05:00Z'), '00:05');
});
