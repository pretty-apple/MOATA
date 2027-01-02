import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { Attempt, Breakdown } from './api.ts';
import {
    buildPartyRows,
    buildPartySegmentRows,
    buildSegmentRows,
    buildShareRows,
    findApproved,
    getPayState,
    splitRule,
} from './fare.ts';

const plain: Breakdown = {
    mode: 'EXTERNAL_POOL',
    subtotal_krw: 9000,
    booking_fee_krw: 0,
    cap_adjustment_krw: 0,
    coupon_discount_krw: 0,
    point_discount_krw: 0,
    payable_amount_krw: 9000,
};
const attempt = (
    status: Attempt['status'],
    payment_id = 'p',
    refundable_krw = 0,
) => ({ status, payment_id, refundable_krw }) as Attempt;

test('줄을 모두 더하면 낼 금액과 같다', () => {
    const rows = buildShareRows({
        ...plain,
        booking_fee_krw: 1000,
        cap_adjustment_krw: 500,
        coupon_discount_krw: 2000,
        point_discount_krw: 1000,
        payable_amount_krw: 6000, // 운영자가 500원을 깎았다
    });
    assert.deepEqual(rows.at(-1), ['금액 정정', '-500원']);
    const sum = rows.reduce(
        (total, [, value]) => total + Number(value.replace(/[,원]/g, '')),
        0,
    );
    assert.equal(sum, 6000);
});

test('0원인 줄은 보여 주지 않는다', () => {
    assert.deepEqual(buildShareRows(plain), [
        ['제안 비율로 나눈 내 몫', '9,000원'],
    ]);
});

test('외부 동승만 제안 비율로 나눴다고 알린다', () => {
    assert.match(splitRule('EXTERNAL_POOL'), /제안에서 본 비율/);
    for (const mode of ['SOLO', 'PARTY_ONLY'] as const) {
        assert.match(splitRule(mode), /직접 탄 구간/);
        assert.deepEqual(buildShareRows({ ...plain, mode }), [
            ['탄 구간의 내 몫', '9,000원'],
        ]);
    }
});

test('타지 않은 구간은 나누지 않는다', () => {
    const segment = { from_name: '가', to_name: '나', fare_krw: 6000 };
    assert.deepEqual(
        buildSegmentRows([
            { ...segment, sequence: 1, rider_count: 2, my_krw: 3000 },
            { ...segment, sequence: 2, rider_count: 1, my_krw: null },
        ]).map(([, value]) => value),
        ['6,000원 · 2명 → 3,000원', '타지 않음'],
    );
});

test('결과를 모르는 결제가 있으면 다시 결제하지 않는다', () => {
    const unpaid = { status: 'UNPAID', is_billing_held: false } as const;
    const state = (...payments: Attempt[]) =>
        getPayState({ ...unpaid, payments });
    assert.equal(state(), 'UNPAID');
    assert.equal(state(attempt('FAILED')), 'RETRY');
    assert.equal(state(attempt('FAILED'), attempt('CHECKING')), 'CHECKING');
    assert.equal(state(attempt('PENDING')), 'CHECKING');
    assert.equal(
        getPayState({ ...unpaid, is_billing_held: true, payments: [] }),
        'HELD',
    );
});

test('카드를 바꾸면 새 승인을 보여 준다', () => {
    assert.equal(
        findApproved([
            attempt('APPROVED', '옛'),
            attempt('APPROVED', '새'),
            attempt('FAILED', '실패'),
        ])?.payment_id,
        '새',
    );
    assert.equal(findApproved([]), undefined);
});

test('옛 결제를 취소하지 못해 새 승인을 되돌렸으면 옛 결제를 보여 준다', () => {
    const payments = [
        attempt('APPROVED', '옛', 6000),
        attempt('APPROVED', '되돌린 새 결제', 0),
    ];
    assert.equal(findApproved(payments)?.payment_id, '옛');
});

test('일행 요금은 상한을 넘은 만큼 빼고 보여 준다', () => {
    const breakdown = {
        segments: [
            {
                sequence: 1,
                meter_fare_krw: 9000,
                rider_count: 3,
                party_amount_krw: 6000,
            },
        ],
        subtotal_krw: 6000,
        booking_fee_krw: 0,
        cap_adjustment_krw: 1000,
        final_fare_krw: 5000,
    };
    assert.deepEqual(buildPartyRows(breakdown), [
        ['우리 일행의 구간 합계', '6,000원'],
        ['상한을 넘어 모아타가 낸 금액', '-1,000원'],
        ['우리 일행이 낼 금액', '5,000원'],
    ]);
    assert.deepEqual(buildPartySegmentRows(breakdown.segments), [
        ['1구간', '9,000원 · 3명 → 우리 일행 6,000원'],
    ]);
});
