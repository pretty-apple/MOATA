import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { DutyStatus } from '../shift/duty.ts';
import { createReporter, createSaved } from './reporter.ts';

const AT = Date.parse('2026-12-24T13:04:00Z');
const PHONE = 5_000_000;

function setup(saved = new Map<string, number>()) {
  const got = { sent: [] as any[], shiftId: 'S1' as string | undefined, duty: 'ONLINE' as DutyStatus, isConnected: true, now: AT as number | null, phone: PHONE };
  const reporter = createReporter({
    send: (message) => got.isConnected && !!got.sent.push(message), now: () => got.now, phoneNow: () => got.phone, current: () => ({ shiftId: got.shiftId, duty: got.duty }),
    saved: { read: (id) => saved.get(id) ?? 0, write: (id, seq) => (saved.set(id, seq), true) },
  });
  reporter.begin(got.shiftId);
  const pass = (ms: number) => {
    got.now! += ms;
    got.phone += ms;
  };
  const fix = (age = 0) => ({ lat: 37.5154, lng: 127.0731, accuracy: 8, time: got.phone - age });
  return { got, reporter, pass, fix };
}

test('명세 모양으로 보내고, 측정 시각은 서버 시각으로 바꾼다', () => {
  const { got, reporter, pass, fix } = setup();
  const one = fix();
  pass(2000);
  reporter.push(one);
  assert.deepEqual(got.sent, [{ type: 'driver.location.report', data: { seq: 1, recorded_at: '2026-12-24T13:04:00.000Z', lat: 37.5154, lng: 127.0731, accuracy_meters: 8 } }]);
});

test('대기 중에는 5초, 배정과 운행 중에는 2.5초마다 보낸다', () => {
  for (const [duty, count] of [['ONLINE', 3], ['ASSIGNED', 5], ['ON_TRIP', 5]] as const) {
    const { got, reporter, pass, fix } = setup();
    got.duty = duty;
    for (let i = 0; i <= 20; i++) {
      reporter.push(fix());
      pass(500);
    }
    assert.equal(got.sent.length, count);
    assert.deepEqual(got.sent.map((m) => m.data.seq), got.sent.map((_, i) => i + 1));
  }
});

test('더 오래됐거나 같은 측정, 너무 묵은 측정은 보내지 않는다', () => {
  const { got, reporter, pass, fix } = setup();
  reporter.push(fix());
  pass(6000);
  reporter.push(fix(6000));
  reporter.push(fix(7000));
  assert.equal(got.sent.length, 1);
  pass(60_000);
  reporter.push(fix(31_000));
  assert.equal(got.sent.length, 1);
});

test('끊긴 동안의 위치는 쌓지 않고, 다시 붙으면 새 측정부터 보낸다', () => {
  const { got, reporter, pass, fix } = setup();
  got.isConnected = false;
  reporter.push(fix());
  pass(1000);
  got.isConnected = true;
  assert.equal(got.sent.length, 0);
  reporter.push(fix());
  assert.deepEqual(got.sent.map((m) => m.data.seq), [1]);
});

test('서버 시각을 모르거나 근무 중이 아니면 보내지 않는다', () => {
  const { got, reporter, fix } = setup();
  got.duty = 'OFFLINE';
  reporter.push(fix());
  got.duty = 'ONLINE';
  got.shiftId = undefined;
  reporter.push(fix());
  got.shiftId = 'S1';
  got.now = null;
  reporter.push(fix());
  assert.equal(got.sent.length, 0);
});

test('배정되면 감시를 다시 시작하지 않아도 2.5초 간격으로 바뀐다', () => {
  const { got, reporter, pass, fix } = setup();
  reporter.push(fix());
  got.duty = 'ASSIGNED';
  pass(2500);
  reporter.push(fix());
  assert.deepEqual(got.sent.map((m) => m.data.seq), [1, 2]);
});

test('근무가 바뀌면 순번을 1부터 다시 세고, 이전 근무에서 잰 위치는 새 근무로 보내지 않는다', () => {
  const { got, reporter, pass, fix } = setup();
  reporter.push(fix());
  pass(5000);
  const held = { ...fix(), lat: 37.51234 };
  pass(1500);
  got.shiftId = 'S2';
  reporter.push(fix());
  assert.equal(got.sent.length, 1, '새 근무로 바꾸기 전에는 보내지 않는다');
  reporter.begin('S2');
  reporter.push(held);
  assert.equal(got.sent.length, 1);
  reporter.push(fix());
  assert.deepEqual(got.sent.map((m) => [m.data.seq, m.data.lat]), [[1, 37.5154], [1, 37.5154]]);
});

test('앱을 다시 열면 같은 측정은 보내지 않고, 같은 근무의 순번을 이어서 올린다', () => {
  const saved = new Map<string, number>();
  const first = setup(saved);
  first.reporter.push(first.fix());
  first.pass(5000);
  const last = first.fix();
  first.reporter.push(last);
  const { got, reporter, pass, fix } = setup(saved);
  got.now! += 5300;
  got.phone += 5300;
  reporter.begin('S1');
  reporter.push(last);
  assert.equal(got.sent.length, 0);
  pass(1000);
  reporter.push(fix());
  assert.equal(got.sent.length, 1);
  assert.ok(got.sent[0].data.seq > 2);
  assert.deepEqual([...saved.keys()], ['S1']);
  assert.ok([...saved.values()].every(Number.isInteger));
});

/** 기기 저장소 하나. 앱을 다시 열어도 남는다. */
function disk() {
  const one = { value: null as string | null, failGets: 0, failSets: 0, writes: 0 };
  const open = () => createSaved({
    get: () => {
      if (one.failGets-- > 0) throw new Error('SecurityError');
      return one.value;
    },
    set: (value) => {
      one.writes++;
      if (one.failSets-- > 0) throw new Error('QuotaExceededError');
      one.value = value;
    },
  });
  return { one, open };
}

/** 앱을 새로 열어 1초마다 잰 위치를 넣고, 보낸 순번을 돌려준다. */
function reopen(saved: ReturnType<typeof createSaved>, shiftId: string, seconds: number) {
  const sent: number[] = [];
  let time = PHONE;
  const reporter = createReporter({ send: (message: any) => !!sent.push(message.data.seq), now: () => time, phoneNow: () => time, current: () => ({ shiftId, duty: 'ONLINE' }), saved });
  reporter.begin(shiftId);
  for (let i = 0; i < seconds; i++, time += 1000) reporter.push({ lat: 37.5, lng: 127, accuracy: 8, time });
  return sent;
}

test('다른 계정의 근무를 다녀와도 각 근무의 순번이 이어진다', () => {
  const { open } = disk();
  assert.equal(open().read('A1'), 0);
  open().write('A1', 100);
  open().write('B1', 100);
  open().write('A1', 200);
  assert.deepEqual([open().read('A1'), open().read('B1'), open().read('C1')], [200, 100, 0]);
});

test('오래된 근무의 순번은 정리하고, 저장값이 망가졌으면 새로 시작한다', () => {
  const { one, open } = disk();
  for (let i = 1; i <= 30; i++) open().write(`S${i}`, 100);
  assert.deepEqual([open().read('S30'), open().read('S1')], [100, 0]);
  assert.ok(one.value!.length < 1000);
  for (const broken of ['{', 'null', '{"S1":"x"}', '[["S1"]]', '["S1",100]']) {
    one.value = broken;
    assert.equal(open().read('S1'), 0, broken);
    assert.equal(open().write('S1', 100), true, broken);
    assert.equal(open().read('S1'), 100, broken);
  }
});

test('저장한 순번을 한 번 읽지 못해도, 다시 읽은 뒤 이어서 올린다', () => {
  const { one, open } = disk();
  assert.deepEqual(reopen(open(), 'A1', 6), [1, 2]);
  one.failGets = 1;
  assert.deepEqual(reopen(open(), 'A1', 7), [101, 102]);
});

test('저장하려고 읽다가 실패해도 다른 근무의 순번을 지우지 않는다', () => {
  const { one, open } = disk();
  reopen(open(), 'A1', 6);
  const b = open();
  assert.equal(b.read('B1'), 0);
  one.failGets = 1;
  assert.equal(b.write('B1', 100), false);
  assert.deepEqual(reopen(b, 'B1', 2), [1]);
  assert.deepEqual(reopen(open(), 'A1', 1), [101]);
});

test('순번을 저장한 뒤에만 보내, 저장이 실패한 직후 앱을 다시 열어도 순번이 줄지 않는다', () => {
  const { one, open } = disk();
  one.failSets = 1;
  assert.deepEqual(reopen(open(), 'S1', 1), []);
  assert.deepEqual(reopen(open(), 'S1', 1), [1]);
  assert.deepEqual(reopen(open(), 'S1', 1), [101]);
});

test('저장소를 계속 쓸 수 없으면 10초 뒤부터는 저장 없이 보내고, 되살아나면 저장된 순번 위로 올린다', () => {
  const { one, open } = disk();
  one.failGets = one.failSets = Infinity;
  assert.deepEqual(reopen(open(), 'S1', 16), [1, 2]);
  one.failGets = one.failSets = 0;
  open().write('S1', 300);
  one.failGets = 11;
  assert.deepEqual(reopen(open(), 'S1', 16), [1, 301]);
});

test('순번은 보낼 때마다 저장하지 않는다', () => {
  let writes = 0;
  const saved = new Map<string, number>();
  const set = saved.set.bind(saved);
  saved.set = (...args) => (writes++, set(...args));
  const { got, reporter, pass, fix } = setup(saved);
  for (let i = 0; i < 100; i++) {
    reporter.push(fix());
    pass(5000);
  }
  assert.deepEqual([got.sent.length, got.sent.at(-1).data.seq, writes], [100, 100, 1]);
});

test('휴대폰 시계를 크게 되돌려도 위치 전송이 오래 멈추지 않는다', () => {
  const { got, reporter, pass, fix } = setup();
  reporter.push(fix());
  got.phone -= 3_600_000;
  pass(5000);
  reporter.push(fix());
  assert.equal(got.sent.length, 2);
});

test('휴대폰 시계가 뒤처져도 미래 시각을 보내지 않고, 서버 시각이 다듬어져도 같은 측정을 다시 보내지 않는다', () => {
  const { got, reporter, pass, fix } = setup();
  const one = fix(-800);
  reporter.push(one);
  assert.equal(got.sent[0].data.recorded_at, '2026-12-24T13:04:00.000Z');
  pass(5000);
  got.now! += 900;
  reporter.push(one);
  reporter.push({ ...one, time: one.time - 300 });
  assert.equal(got.sent.length, 1);
});

test('15초 넘게 하나도 보내지 못하면 멈춘 것으로 알리고, 다시 보내면 푼다', () => {
  const { got, reporter, pass, fix } = setup();
  assert.equal(reporter.isSilent(), false);
  got.isConnected = false;
  pass(15_001);
  reporter.push(fix());
  assert.equal(reporter.isSilent(), true);
  got.isConnected = true;
  reporter.push(fix());
  assert.equal(reporter.isSilent(), false);
  pass(15_001);
  assert.equal(reporter.isSilent(), true);
  reporter.begin(undefined);
  assert.equal(reporter.isSilent(), false);
});
