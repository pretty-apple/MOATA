import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { Coupon } from './api.ts';
import {
    describeEntry,
    isSame,
    koreanDate,
    listChoices,
    readPoint,
} from './benefits.ts';

test('포인트는 비우면 0이고, 한도를 넘거나 숫자가 아니면 null이다', () => {
    assert.equal(readPoint('', 1000), 0);
    assert.equal(readPoint(' 1,000 ', 1000), 1000);
    assert.equal(readPoint('1001', 1000), null);
    assert.equal(readPoint('-1', 1000), null);
    assert.equal(readPoint('1.5', 1000), null);
    assert.equal(readPoint('백', 1000), null);
});

test('이력은 부호를 붙이되, 예약할 때 이미 뺀 사용 완료에는 붙이지 않는다', () => {
    const describe = (
        kind: 'POINT' | 'COUPON',
        action: 'ISSUE' | 'RESERVE' | 'USE' | 'RELEASE',
        amount: number,
    ) => Object.values(describeEntry({ kind, action, amount })).join(' ');
    assert.equal(describe('POINT', 'ISSUE', 1500), '포인트 받음 +1,500P');
    assert.equal(describe('POINT', 'RESERVE', -300), '포인트 사용 예약 -300P');
    assert.equal(describe('POINT', 'USE', -300), '포인트 사용 완료 300P');
    assert.equal(describe('COUPON', 'RELEASE', 2000), '쿠폰 예약 취소 +2,000원');
});

test('쓸 수 있는 쿠폰과 이 호출에 잡아 둔 쿠폰만 고른다', () => {
    const coupon = (coupon_id: string, status: Coupon['status']): Coupon => ({
        coupon_id,
        status,
        name: '쿠폰',
        amount_krw: 2000,
        condition: 'POOL_ONLY',
        expires_at: '2027-01-31T14:59:59Z',
    });
    const mine = [
        coupon('a', 'AVAILABLE'),
        coupon('b', 'RESERVED'),
        coupon('c', 'RESERVED'),
        coupon('d', 'USED'),
        coupon('e', 'EXPIRED'),
    ];
    const ids = (reserved: string | null) =>
        listChoices(mine, reserved).map((c) => c.coupon_id);
    assert.deepEqual(ids('b'), ['a', 'b']);
    assert.deepEqual(ids(null), ['a']);
});

test('고른 것이 그대로인지와 한국 날짜', () => {
    const old = { coupon_id: 'a', point_amount: 0 };
    assert.equal(isSame(old, { ...old }), true);
    assert.equal(isSame(old, { ...old, point_amount: 1 }), false);
    assert.equal(isSame(old, { ...old, coupon_id: null }), false);
    assert.equal(koreanDate('2027-01-31T14:59:59Z'), '2027. 1. 31.');
});
