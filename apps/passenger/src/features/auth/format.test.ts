import assert from 'node:assert/strict';
import { test } from 'node:test';

import { birthInput, digits, isoDate, phoneInput } from './format.ts';

test('휴대폰 번호는 숫자만 남기고 띄어 보여 준다', () => {
  assert.equal(digits('010-1234 5678'), '01012345678');
  assert.equal(phoneInput('010'), '010');
  assert.equal(phoneInput('0101234'), '010 1234');
  assert.equal(phoneInput('010-1234-56789'), '010 1234 5678');
});

test('생년월일은 있는 날짜만 받는다', () => {
  assert.equal(birthInput('20010315'), '2001. 03. 15');
  assert.equal(birthInput('200103'), '2001. 03');
  assert.equal(isoDate('2001. 03. 15'), '2001-03-15');
  assert.equal(isoDate('2000. 02. 29'), '2000-02-29');
  for (const wrong of ['2001. 02. 29', '2001. 13. 01', '2001. 03', '', '0001. 01. 01', '2999. 01. 01']) assert.equal(isoDate(wrong), null);
});
