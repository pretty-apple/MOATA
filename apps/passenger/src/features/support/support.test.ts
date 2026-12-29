import assert from 'node:assert/strict';
import { test } from 'node:test';

import { buildCase, buildLostItem, nameCategory } from './support.ts';

const draft = { category: 'FARE', body: ' 요금이 달라요 ', plate: '', tripId: undefined };

test('문의는 운행 없이도 보내고, 운행을 알면 함께 보낸다', () => {
    assert.deepEqual(buildCase(draft), { category: 'FARE', body: '요금이 달라요' });
    assert.deepEqual(buildCase({ ...draft, tripId: 't1' }), {
        category: 'FARE',
        body: '요금이 달라요',
        trip_id: 't1',
    });
    assert.equal(buildCase({ ...draft, category: '' }), null);
    assert.equal(buildCase({ ...draft, body: '  ' }), null);
});

test('불편 신고는 운행이 있어야 하고, 차량 번호는 차가 다를 때만 보낸다', () => {
    const report = { ...draft, category: 'VEHICLE_MISMATCH', plate: ' 12가3456 ' };
    assert.equal(buildCase(report), null);
    assert.equal(
        buildCase({ ...report, tripId: 't1' })?.reported_plate_number,
        '12가3456',
    );
    const changed = buildCase({ ...report, category: 'EXTRA_CHARGE', tripId: 't1' });
    assert.equal(changed && 'reported_plate_number' in changed, false);
});

test('분실물은 이름만 있어도 접수하고, 안 적은 칸은 비워 보낸다', () => {
    const lost = { name: ' 우산 ', features: ' ', location: '', lostAt: null };
    assert.deepEqual(buildLostItem(lost), {
        item_name: '우산',
        features: null,
        lost_location: null,
        lost_at: null,
    });
    assert.equal(buildLostItem({ ...lost, name: ' ' }), null);
});

test('모르는 종류도 코드 대신 문의로 보인다', () => {
    assert.equal(nameCategory('NO_SHOW'), '미탑승 신고');
    assert.equal(nameCategory('SOMETHING_NEW'), '문의');
});
