import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createResend } from '../ride-request/call.ts';
import type { Reservation, ReservationStatus } from './api.ts';
import { buildCallNow, canCallNow, followUpHref } from './follow-up.ts';

const AT = '2026-12-29T12:00:00Z';
const failed: Reservation = {
    reservation_id: 'r1',
    call_id: 'c1',
    status: 'UNMATCHED',
    scheduled_at: AT,
    origin: { name: '문정역', address: '', lat: 37.48, lng: 127.12 },
    destination: { name: '잠실역', address: '올림픽로', lat: 37.51, lng: 127.1 },
    via: null,
    taxi_type: 'DELUXE',
    headcount: 3,
    fare_estimate_krw: 9000,
    booking_fee_krw: 2000,
};

test('기사를 찾지 못해 끝난 예약만 지금 부를 수 있다', () => {
    const others: ReservationStatus[] = [
        'REQUESTED',
        'PROVISIONAL',
        'CONFIRMED',
        'BOARDED',
        'COMPLETED',
        'CANCELED',
        'NO_SHOW',
    ];
    assert.equal(canCallNow(failed), true);
    for (const status of others) assert.equal(canCallNow({ status }), false);
});

test('같은 장소, 차종, 인원으로 원호출을 이어 부른다', () => {
    const body = buildCallNow(failed, 'pm_1', AT);
    assert.deepEqual(body, {
        mode: 'SOLO',
        origin: { ...failed.origin, address: '문정역' }, // 빈 주소는 서버가 받지 않는다
        destination: failed.destination,
        taxi_type: 'DELUXE',
        headcount: 3,
        ready_at: AT,
        wait_limit_minutes: 10,
        payment_type: 'CARD',
        method_id: 'pm_1',
        parent_call_id: 'c1',
    });
    const via = { name: '석촌역', address: '송파대로', lat: 37.5, lng: 127.1 };
    assert.deepEqual(buildCallNow({ ...failed, via }, 'pm_1', AT).via, via);
});

test('서버가 남긴 후속으로 간다. 다른 신청이 먼저였을 때만 알린다', () => {
    const booked = { call_id: 'c2', reservation_id: 'r2', scheduled_at: AT };
    const called = { call_id: 'c3', reservation_id: null, scheduled_at: null };
    const reservation = '/me/reservations/[reservationId]';
    const at = '2026-12-29T21:00:00+09:00'; // 같은 시각
    assert.deepEqual(followUpHref(booked, at), {
        pathname: reservation,
        params: { reservationId: 'r2' },
    });
    for (const wanted of ['2026-12-29T21:30:00+09:00', null])
        assert.deepEqual(followUpHref(booked, wanted), {
            pathname: reservation,
            params: { reservationId: 'r2', isEarlier: '1' },
        });
    for (const wanted of [at, null])
        assert.deepEqual(followUpHref(called, wanted), {
            pathname: '/calls/[callId]',
            params: { callId: 'c3' },
        });
});

test('답을 받지 못하면 같은 본문을 다시 보내 같은 멱등키를 쓴다', async () => {
    const sent: string[] = [];
    let now = Date.parse(AT);
    const answer = { call_id: 'c2' };
    const send = createResend(
        async (body: ReturnType<typeof buildCallNow>) => {
            sent.push(JSON.stringify(body));
            if (sent.length === 1) throw new Error('연결 끊김');
            return answer;
        },
        () => now,
    );
    const make = (at: string) => buildCallNow(failed, 'pm_1', at);
    await assert.rejects(send(0, make));
    now += 60_000;
    assert.equal(await send(0, make), answer);
    assert.equal(sent.length, 2);
    assert.equal(sent[0], sent[1]);
});
