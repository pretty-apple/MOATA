import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { Attempt, RequestedTask } from './api.ts';
import {
    canChangeCard,
    canReport,
    describeTask,
    listLatest,
    readAmount,
    readPaidAt,
    toKoreanFields,
} from './tasks.ts';

const paid = {
    payment_id: 'p1',
    status: 'APPROVED',
    refundable_krw: 6000,
    previous_payment_id: null,
} as Attempt;
const task = (
    kind: RequestedTask['kind'],
    status: RequestedTask['status'],
    task_id = 't',
): RequestedTask => ({ task_id, kind, status });
const receipt = (tasks: RequestedTask[] = [], payments = [paid]) => ({
    payable_krw: 6000,
    payments,
    tasks,
});

test('처리 중인 요청이 있으면 카드 변경도 신고도 새로 받지 않는다', () => {
    assert.equal(canChangeCard(receipt(), paid), true);
    assert.equal(canReport(receipt(), paid), true);
    for (const status of ['QUEUED', 'PROCESSING', 'CHECKING'] as const)
        for (const kind of ['CARD_CHANGE', 'DUPLICATE_CORRECTION'] as const) {
            const busy = receipt([task(kind, status)]);
            assert.equal(canChangeCard(busy, paid), false);
            assert.equal(canReport(busy, paid), false);
        }
});

test('실패한 요청은 다시 할 수 있고, 확인된 신고는 다시 하지 않는다', () => {
    const failed = receipt([
        task('CARD_CHANGE', 'FAILED'),
        task('DUPLICATE_CORRECTION', 'FAILED'),
    ]);
    assert.equal(canChangeCard(failed, paid), true);
    assert.equal(canReport(failed, paid), true);
    const confirmed = receipt([task('DUPLICATE_CORRECTION', 'SUCCEEDED')]);
    assert.equal(canReport(confirmed, paid), false);
});

test('일부라도 돌려받았거나 바꾸려다 되돌린 결제는 카드를 바꿀 수 없다', () => {
    const refunded = { ...paid, refundable_krw: 5000 };
    assert.equal(canChangeCard(receipt([], [refunded]), refunded), false);
    const undone = {
        ...paid,
        payment_id: 'p2',
        refundable_krw: 0,
        previous_payment_id: 'p1',
    };
    assert.equal(canChangeCard(receipt([], [paid, undone]), paid), false);
    const declined = { ...undone, status: 'FAILED' } as Attempt;
    assert.equal(canChangeCard(receipt([], [paid, declined]), paid), true);
    assert.equal(canChangeCard({ ...receipt(), payable_krw: 0 }, paid), false);
});

test('종류마다 마지막 요청만 보여 준다', () => {
    const tasks = [
        task('CARD_CHANGE', 'FAILED', '1'),
        task('DUPLICATE_CORRECTION', 'FAILED', '2'),
        task('CARD_CHANGE', 'SUCCEEDED', '3'),
    ];
    assert.deepEqual(
        listLatest(tasks).map((one) => one.task_id),
        ['2', '3'],
    );
});

test('실패하면 이유와 함께 원래 결제가 남았다고 알린다', () => {
    const failed = { kind: 'CARD_CHANGE', status: 'FAILED' } as const;
    const { title, body } = describeTask({
        ...failed,
        fail_reason: '카드를 찾을 수 없습니다.',
    });
    assert.equal(title, '카드를 바꾸지 못했어요');
    assert.match(body, /^카드를 찾을 수 없습니다\. 처음 결제가 그대로/);
    assert.match(
        describeTask({ ...failed, fail_reason: null }).body,
        /^처음 결제가/,
    );
});

test('적은 날짜와 시각을 한국 시간으로 보낸다', () => {
    const at = readPaidAt('2026-12-28', '9:05');
    assert.equal(at, '2026-12-28T09:05:00+09:00');
    assert.equal(readPaidAt('2026. 12. 28', '0905'), at);
    assert.deepEqual(toKoreanFields('2026-12-27T15:30:00Z'), {
        date: '2026-12-28',
        time: '00:30',
    });
    for (const [date, time] of [
        ['2026-02-30', '10:00'],
        ['2026-13-01', '10:00'],
        ['2026-12-28', '24:00'],
        ['2026-12-28', '10:60'],
        ['2026-12', '10:00'],
        ['2026-12-28', ''],
    ])
        assert.equal(readPaidAt(date, time), null, `${date} ${time}`);
});

test('현장에서 낸 금액은 1원부터 1,000만 원까지다', () => {
    assert.equal(readAmount(' 12,000 '), 12000);
    assert.equal(readAmount('10000000'), 10_000_000);
    for (const text of ['', '0', '-5', '1.5', '12000원', '10000001'])
        assert.equal(readAmount(text), null, text);
});
