import assert from 'node:assert/strict';
import { test } from 'node:test';

import { changeOf, interruptProblem, isFresh, latest, situationOf } from './interrupt.ts';
import { riding } from './fixture.ts';
import { canArrive } from './rules.ts';

const NOW = 1_000_000;
const at = (age: number, accuracy = 5) => ({ lat: 37.5, lng: 127, accuracy, heading: null, time: NOW - age });
const input = { reason: 'ACCIDENT', meter: '9000', last: 9000, position: at(1000), now: NOW, gpsProblem: '' } as const;

test('사유, 미터 금액, 위치가 모두 맞아야 중단할 수 있다', () => {
  assert.equal(interruptProblem(input), '');
  assert.equal(interruptProblem({ ...input, reason: null }), '중단 사유를 골라 주세요.');
  assert.equal(interruptProblem({ ...input, meter: '' }), '미터 금액을 입력해 주세요.');
  assert.equal(interruptProblem({ ...input, meter: '8999' }), '앞에서 입력한 금액보다 작을 수 없어요.');
  assert.equal(interruptProblem({ ...input, meter: '0', last: null }), '');
});

test('쓸 위치가 없으면 이유를 알려 준다', () => {
  assert.equal(interruptProblem({ ...input, position: null }), '지금 위치를 찾고 있어요.');
  assert.equal(interruptProblem({ ...input, position: at(60_001) }), '지금 위치를 찾고 있어요.');
  assert.equal(interruptProblem({ ...input, position: null, gpsProblem: '휴대폰의 위치 기능을 켜 주세요.' }), '휴대폰의 위치 기능을 켜 주세요.');
  assert.equal(interruptProblem({ ...input, gpsProblem: '휴대폰의 위치 기능을 켜 주세요.' }), '');
});

test('오차가 큰 최근 위치로 중단할 수 있지만 도착 처리는 할 수 없다', () => {
  assert.equal(isFresh(at(1000, 2000), NOW), true);
  assert.equal(canArrive(at(1000, 2000), NOW), false);
});

test('1분보다 오래된 위치로는 중단할 수 없다', () => {
  assert.equal(isFresh(at(60_000), NOW), true);
  assert.equal(isFresh(at(60_001), NOW), false);
  assert.equal(isFresh(null, NOW), false);
});

test('두 위치 중 더 최근 것을 쓴다', () => {
  assert.equal(latest(at(3000), at(1000))?.time, NOW - 1000);
  assert.equal(latest(at(1000, 2000), at(3000))?.time, NOW - 1000);
  assert.equal(latest(null, at(1000))?.time, NOW - 1000);
  assert.equal(latest(null, null), null);
});

test('정차나 남은 승객이 바뀌면 다시 확인받고 버전만 바뀌면 그대로다', () => {
  const before = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 3]);
  const after = riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3]);
  const moved = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 4]);
  assert.notEqual(situationOf(before), situationOf(after));
  assert.notEqual(situationOf(before), situationOf(moved));
  assert.notEqual(situationOf(before), situationOf({ ...before, meter_total_krw: 9000 }));
  assert.equal(situationOf(before), situationOf({ ...before, state_version: 99 }));
});

test('무엇이 바뀌었는지 알려 준다', () => {
  const before = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 3]);
  assert.equal(changeOf(before, riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3])), 'a* 님이 내렸어요.');
  assert.equal(changeOf(before, riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 4])), '운행 정보가 바뀌었어요.');
  assert.equal(changeOf(before, { ...before, state_version: 99 }), '');
});
