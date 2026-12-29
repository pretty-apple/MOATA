import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createAlternatives, type Option, type Target } from './mode-alternatives.ts';

const NOW = Date.parse('2026-12-29T07:00:00Z');
const TARGET: Target = { session: 1, callId: 'C1', version: 2, mode: 'EXTERNAL_POOL' };
const CALL = { session: 1, canCompare: true, call_id: 'C1', state_version: 2, mode: 'EXTERNAL_POOL' as const, trip_id: null };
const SOLO: Option = { mode: 'SOLO', fareKrw: 12000, seconds: 600, expiresAt: '2026-12-29T07:01:00Z' };
const PARTY: Option = { mode: 'PARTY_ONLY', fareKrw: null, seconds: null, expiresAt: null };
const loaded = (options: Option[] = [SOLO, PARTY]) => {
  const store = createAlternatives();
  store.receive(store.begin(TARGET), options, NOW);
  return store;
};

test('받은 대안을 그대로 보이고 모르는 값을 0으로 바꾸지 않는다', () => {
  const store = loaded([SOLO, { ...PARTY, fareKrw: -1, seconds: Number.NaN }]);
  assert.deepEqual(store.view(CALL, NOW), { kind: 'READY', options: [SOLO, PARTY], request: 1 });
  assert.deepEqual(createAlternatives().view(CALL, NOW), { kind: 'IDLE', options: [] });
});

test('지금 방식·틀린 항목·만료를 빼고 남는 것이 없으면 빈 결과다', () => {
  const store = loaded([{ ...SOLO, mode: 'EXTERNAL_POOL' }, { ...SOLO, mode: 'BUS' as never }, { ...SOLO, expiresAt: 'x' }, SOLO, PARTY, PARTY]);
  assert.deepEqual(store.view(CALL, NOW).options, [SOLO, PARTY]);
  assert.deepEqual(store.view(CALL, NOW + 60_000).options, [PARTY]);
  assert.deepEqual(store.view(CALL, null).options, [PARTY]);
  assert.equal(loaded([]).view(CALL, NOW).kind, 'EMPTY');
});

test('늦은 답과 실패는 옛 요청 것이면 버리고, 호출·버전이 바뀌거나 배정되면 지운다', () => {
  const store = createAlternatives();
  const old = store.begin(TARGET);
  const fresh = store.begin(TARGET);
  store.receive(old, [SOLO], NOW);
  store.fail(old);
  assert.equal(store.view(CALL, NOW).kind, 'LOADING');
  store.receive(fresh, [SOLO], NOW);
  for (const call of [null, { ...CALL, call_id: 'C2' }, { ...CALL, state_version: 3 }, { ...CALL, mode: 'SOLO' as const }, { ...CALL, trip_id: 'T' }]) {
    store.receive(store.begin(TARGET), [SOLO], NOW);
    assert.deepEqual(store.view(call, NOW), { kind: 'IDLE', options: [] }, JSON.stringify(call));
  }
  store.fail(store.begin(TARGET));
  assert.deepEqual(store.view(CALL, NOW), { kind: 'ERROR', options: [] });
});

test('선택은 확인 화면으로 넘길 값만 주고 사라진 대안은 고르지 못한다', () => {
  const store = loaded();
  assert.deepEqual(store.pick(1, 'SOLO', CALL, NOW), { callId: 'C1', version: 2, mode: 'SOLO' });
  assert.equal(store.view(CALL, NOW).options.length, 2);
  assert.equal(loaded().pick(1, 'SOLO', CALL, NOW + 60_000), null);
  assert.equal(loaded().pick(1, 'SOLO', { ...CALL, state_version: 3 }, NOW), null);
});

test('없는 날짜·빈 호출 ID·불완전한 버전이면 보이지 않는다', () => {
  for (const at of ['2027-02-30T07:00:00Z', '2027-01-01', '2027-01-01T07:00:00+24:00']) {
    assert.equal(loaded([{ ...SOLO, expiresAt: at }]).view(CALL, NOW).kind, 'EMPTY', at);
  }
  for (const [callId, version] of [['', 2], ['  ', 2], [undefined, 2], [17, 2], ['C1', undefined], ['C1', -1]] as never[][]) {
    const store = createAlternatives();
    store.receive(store.begin({ ...TARGET, callId, version }), [SOLO], NOW);
    const call = { ...CALL, call_id: callId, state_version: version };
    assert.equal(store.view(call, NOW).kind, 'IDLE', JSON.stringify([callId, version]));
    assert.equal(store.pick(1, 'SOLO', call, NOW), null);
  }
});

test('로그아웃·배정·상위 버전으로 무효가 된 조회는 되살아나지 않는다', () => {
  for (const gone of [null, { ...CALL, session: 2 }, { ...CALL, trip_id: 'T' }, { ...CALL, state_version: 3 }, { ...CALL, canCompare: false }]) {
    const store = createAlternatives();
    const old = store.begin(TARGET);
    assert.equal(store.view(gone, NOW).kind, 'IDLE', JSON.stringify(gone));
    store.receive(old, [SOLO], NOW);
    assert.equal(store.view(CALL, NOW).kind, 'IDLE', JSON.stringify(gone));
    assert.equal(store.pick(old, 'SOLO', CALL, NOW), null);
  }
  assert.equal(loaded().view({ ...CALL, session: 2 }, NOW).kind, 'IDLE');
});

test('밖에서 객체를 고쳐도 조회 대상과 보이는 값이 바뀌지 않는다', () => {
  const store = createAlternatives();
  const target = { ...TARGET };
  const request = store.begin(target);
  Object.assign(target, { callId: 'C2', version: 3 });
  store.receive(request, [SOLO], NOW);
  Object.assign(store.view(CALL, NOW).options[0], { mode: 'PARTY_ONLY', expiresAt: null });
  assert.equal(store.pick(request, 'PARTY_ONLY', CALL, NOW), null);
  assert.deepEqual(store.view(CALL, NOW).options, [SOLO]);
  assert.equal(store.view(CALL, NOW + 60_000).kind, 'EMPTY');
});

test('확인 화면에는 한 번만 넘기고, 이전 목록의 버튼은 고르지 못한다', () => {
  const store = loaded();
  assert.ok(store.pick(1, 'SOLO', CALL, NOW));
  assert.equal(store.pick(1, 'SOLO', CALL, NOW), null);
  assert.equal(store.pick(1, 'PARTY_ONLY', CALL, NOW), null);
  const next = store.begin(TARGET);
  store.receive(next, [SOLO], NOW);
  assert.equal(store.pick(1, 'SOLO', CALL, NOW), null);
  assert.ok(store.pick(next, 'SOLO', CALL, NOW));
});

test('이전 목록의 버튼은 새 조회를 무효로 만들지 않는다', () => {
  for (const next of [{ ...TARGET, version: 3 }, { ...TARGET, session: 2 }, { ...TARGET, callId: 'C2' }]) {
    const call = { ...CALL, session: next.session, call_id: next.callId, state_version: next.version };
    for (const isLoaded of [false, true]) {
      const store = loaded();
      const request = store.begin(next);
      if (isLoaded) store.receive(request, [SOLO], NOW);
      assert.equal(store.pick(1, 'SOLO', CALL, NOW), null);
      if (!isLoaded) store.receive(request, [SOLO], NOW);
      assert.equal(store.view(call, NOW).kind, 'READY', JSON.stringify([next, isLoaded]));
      assert.ok(store.pick(request, 'SOLO', call, NOW));
    }
  }
});
