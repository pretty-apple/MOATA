import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { Reservation } from './api.ts';
import {
    buildChanges,
    canCancel,
    canChange,
    clockOf,
    nameTime,
    readTime,
    REASONS,
    suggestTime,
} from './reservation.ts';

const now = Date.parse('2026-12-28T18:00:20+09:00');
const origin = { name: '문정역', address: '송파대로', lat: 37.48, lng: 127.12 };
const destination = { name: '잠실역', address: '올림픽로', lat: 37.51, lng: 127.1 };
const old: Reservation = {
    reservation_id: 'r1',
    call_id: 'c1',
    status: 'REQUESTED',
    scheduled_at: '2026-12-28T10:30:00Z',
    origin,
    destination,
    via: null,
    taxi_type: 'MEDIUM',
    headcount: 1,
    fare_estimate_krw: 9000,
    booking_fee_krw: 2000,
};

test('오늘 10분 뒤부터 예약하고, 적은 시각을 한국 시간으로 보낸다', () => {
    const at = '2026-12-28T19:30:00+09:00';
    assert.deepEqual(readTime('19:30', now), { scheduledAt: at, hint: '' });
    assert.equal(readTime(' 1930 ', now).scheduledAt, at);
    assert.match(readTime('18:10', now).hint, /18:11부터/);
    assert.equal(
        readTime('18:11', now).scheduledAt,
        '2026-12-28T18:11:00+09:00',
    );
    for (const wrong of ['25:00', '18:60', '저녁'])
        assert.match(readTime(wrong, now).hint, /18:30처럼/, wrong);
    assert.deepEqual(readTime('', now), { scheduledAt: null, hint: '' });
});

test('자정이 가까우면 예약할 수 없다고 알린다', () => {
    const late = Date.parse('2026-12-28T23:50:00+09:00');
    assert.match(readTime('23:59', late).hint, /자정이 지난 뒤/);
    assert.equal(suggestTime(late), '');
    assert.equal(suggestTime(now), '19:10');
});

test('바뀐 것만 보낸다', () => {
    const same = '2026-12-28T19:30:00+09:00';
    assert.equal(clockOf(old.scheduled_at), '19:30');
    assert.equal(buildChanges(old, old, same), null);
    const place = { ...origin, name: '가락시장역', address: '', lat: 37.49 };
    assert.deepEqual(buildChanges(old, { origin: place, destination }, same), {
        origin: { ...place, address: '가락시장역' },
    });
    const renamed = { ...origin, address: '송파대로 지하 257' };
    assert.deepEqual(
        buildChanges(old, { origin: renamed, destination }, same),
        { origin: renamed },
    );
    const later = '2026-12-28T20:00:00+09:00';
    assert.deepEqual(buildChanges(old, old, later), { scheduled_at: later });
});

test('기기 시간대와 상관없이 한국 시간으로 보여 준다', () => {
    const zone = process.env.TZ;
    process.env.TZ = 'America/New_York';
    try {
        assert.match(nameTime(old.scheduled_at), /28.*7:30/);
    } finally {
        if (zone === undefined) delete process.env.TZ;
        else process.env.TZ = zone;
    }
});

test('기사를 찾기 전에만 바꾸고, 출발하기 전까지 취소한다', () => {
    assert.equal(canChange(old), true);
    assert.equal(canChange({ status: 'CONFIRMED' }), false);
    assert.equal(canCancel({ status: 'CONFIRMED' }), true);
    assert.equal(canCancel({ status: 'BOARDED' }), false);
    for (const [code] of REASONS) assert.match(code, /^[A-Z][A-Z_]{0,49}$/);
});
