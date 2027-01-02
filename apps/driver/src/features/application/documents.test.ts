import assert from 'node:assert/strict';
import test from 'node:test';

import { missingKinds, type Application } from './documents.ts';

const vehicle = { plate_number: '서울 32바 4821', taxi_type: 'MEDIUM', capacity: 4, ownership: 'PERSONAL', company_name: null, model: '쏘나타', color: '은색' } as const;
const last = (status: Application['status'], results: string[]): Application => ({
  application_id: 'app_1', type: 'SIGNUP', status, reason: null, submitted_at: '', reviewed_at: null, vehicle,
  documents: (['DRIVER_PHOTO', 'DRIVER_LICENSE', 'TAXI_LICENSE', 'VEHICLE_REGISTRATION'] as const).map((kind, i) => ({ document_id: kind, kind, result: results[i] as 'VERIFIED' })),
});
const checked = last('NEEDS_INFO', ['VERIFIED', 'VERIFIED', 'VERIFIED', 'RESUBMIT']);
const same = { ...vehicle, plate_number: '서울32바4821' };

test('처음 신청은 모든 서류, 차량 변경은 등록증만', () => {
  assert.deepEqual(missingKinds('SIGNUP', null, same, ''), ['DRIVER_PHOTO', 'DRIVER_LICENSE', 'TAXI_LICENSE', 'VEHICLE_REGISTRATION']);
  assert.deepEqual(missingKinds('VEHICLE_CHANGE', null, same, ''), ['VEHICLE_REGISTRATION']);
});

test('확인된 서류는 빼고, 내용이 바뀌면 다시 받는다', () => {
  assert.deepEqual(missingKinds('SIGNUP', checked, same, ''), ['VEHICLE_REGISTRATION']);
  assert.deepEqual(missingKinds('SIGNUP', checked, same, '서울-1'), ['TAXI_LICENSE', 'VEHICLE_REGISTRATION']);
  const all = last('NEEDS_INFO', ['VERIFIED', 'VERIFIED', 'VERIFIED', 'VERIFIED']);
  assert.deepEqual(missingKinds('SIGNUP', all, same, ''), []);
  assert.deepEqual(missingKinds('SIGNUP', all, { ...same, capacity: 5 }, ''), ['VEHICLE_REGISTRATION']);
  assert.deepEqual(missingKinds('SIGNUP', all, { ...same, ownership: 'CORPORATE', company_name: '한빛운수' }, ''), ['VEHICLE_REGISTRATION']);
});

test('반려되면 모두 다시 받는다', () => {
  assert.equal(missingKinds('SIGNUP', last('REJECTED', ['VERIFIED', 'PENDING', 'PENDING', 'PENDING']), same, '').length, 4);
});

test('사진 없이 신청했던 기사는 보완할 때 사진을 낸다', () => {
  const old = { ...checked, documents: checked.documents.filter(({ kind }) => kind !== 'DRIVER_PHOTO') };
  assert.deepEqual(missingKinds('SIGNUP', old, same, ''), ['DRIVER_PHOTO', 'VEHICLE_REGISTRATION']);
});
