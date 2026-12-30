import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { TripDetail } from './api.ts';
import { getReviewState } from './review.ts';
import { buildFareRows, buildRideRows } from './trip.ts';

const trip: TripDetail = {
    trip_id: 't1',
    trip_no: 'T-1',
    trip_status: 'COMPLETED',
    mode: 'EXTERNAL_POOL',
    boarded_at: '2026-12-28T09:30:00Z',
    alighted_at: '2026-12-28T10:00:00Z',
    driver: { driver_id: 'd1', display_name: '김**', rating: 4.5 },
    vehicle: {
        plate_number: '12가3456',
        model: '카니발',
        taxi_type: 'LARGE',
        color: null,
    },
    order_id: 'o1',
    share_id: 's1',
    solo_fare_estimate_krw: 18000,
    party_final_fare_krw: 12000,
    my_share_amount_krw: 9000,
    my_paid_amount_krw: 9000,
    review: null,
};

test('이용 정보에서 없는 값은 비워 둔다', () => {
    const rows = new Map(buildRideRows(trip));
    assert.equal(rows.get('차량'), '12가3456\n대형 · 카니발');
    assert.equal(rows.get('기사'), '김** · 평점 4.5');
    assert.match(rows.get('탄 시각')!, /6:30/);
    const canceled = { ...trip, boarded_at: null, alighted_at: null };
    assert.equal(
        new Map(buildRideRows(canceled)).get('탄 시각'),
        '타지 않음',
    );
});

test('혼자 탔으면 일행 요금을 따로 보여 주지 않는다', () => {
    assert.deepEqual(
        buildFareRows(trip).map(([name]) => name),
        ['혼자 탔을 때 예상', '우리 일행 요금', '내 요금', '낸 금액'],
    );
    assert.equal(buildFareRows({ ...trip, mode: 'SOLO' }).length, 3);
});

test('내리고 결제까지 마친 운행만 평가한다', () => {
    assert.equal(getReviewState(trip, true), 'OPEN');
    assert.equal(getReviewState(trip, false), 'UNPAID');
    assert.equal(getReviewState({ ...trip, alighted_at: null }, true), 'NONE');
    const review = { rating: 5, tags: [], comment: null, created_at: '' };
    assert.equal(getReviewState({ ...trip, review }, true), 'DONE');
});
