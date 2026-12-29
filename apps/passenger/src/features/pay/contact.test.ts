import assert from 'node:assert/strict';
import { test } from 'node:test';

import { readContact } from './contact.ts';

test('KG이니시스가 받는 연락처만 넘긴다', () => {
    assert.deepEqual(readContact('010-1234 5678', ' name.a1@example.co.kr '), {
        phoneNumber: '01012345678',
        email: 'name.a1@example.co.kr',
    });
    for (const [phone, email] of [
        ['', 'a@example.com'],
        ['02-123-4567', 'a@example.com'],
        ['01012345678', ''],
        ['01012345678', 'a@example'],
        ['01012345678', 'a+b@example.com'],
        ['01012345678', 'a_b@example.com'],
    ]) {
        assert.equal(readContact(phone, email), null, `${phone} ${email}`);
    }
});
