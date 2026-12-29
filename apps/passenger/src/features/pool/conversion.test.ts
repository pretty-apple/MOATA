import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createPoolApi, type ConversionBody, type ConversionEstimate, type ConversionReceipt, type ConvertedCall, type TargetMode } from './api.ts';
import { CAN_SUBMIT, NOTICE, createConversion, isEstimateOf, targetOf } from './conversion.ts';

const NOW = Date.parse('2026-12-29T10:00:00Z');
const QUOTES = ['a', 'b', 'c'].map((c) => `cq_${c.repeat(32)}`);
const failed = (status: number, code = 'X') => Object.assign(new Error('안내'), { status, code });
const call = (change: Partial<ConvertedCall> = {}): ConvertedCall => ({ call_id: 'call_1', mode: 'EXTERNAL_POOL', state_version: 4, headcount: 1, ...change });
const estimate = (change: Partial<ConversionEstimate> = {}): ConversionEstimate => ({
  target_mode: 'SOLO', route_plan_id: null, route_version: null, total_fare_estimate_krw: 12000, my_fare_estimate_krw: 12000,
  calculated_at: '2026-12-29T10:00:00Z', quote_id: QUOTES[0], expires_at: '2026-12-29T10:01:00Z', ...change,
});
const PARTY = { target_mode: 'PARTY_ONLY', route_plan_id: 'rtp_1', route_version: 2, my_fare_estimate_krw: 7000 } as const;
const receipt = (change: Partial<ConversionReceipt> = {}): ConversionReceipt => ({
  previous_call_id: 'call_1', call_id: 'call_2', mode: 'SOLO', status: 'REQUESTED', ...change,
});

type Answer<T> = T | Error | Promise<T>;
type Answers = { calls?: Answer<ConvertedCall>[]; estimates?: Answer<ConversionEstimate>[]; receipts?: Answer<ConversionReceipt>[] };

// 4번 순번의 호출을 보고 있는 화면. 답은 준비한 순서대로 준다
function open({ calls = [], estimates = [], receipts = [] }: Answers = {}, isOpen = true) {
  const world = { now: NOW as number | null, top: 4, isFocused: true, session: 'sid_1' };
  const seen = { modes: [] as TargetMode[], sent: [] as [string, ConversionBody][], changes: 0, converted: [] as string[] };
  const next = async <T>(answers: Answer<T>[], usual?: T): Promise<T> => {
    const answer = answers.length ? answers.shift()! : usual;
    if (answer === undefined) throw new Error('준비하지 않은 요청');
    if (answer instanceof Error) throw answer;
    return answer;
  };
  let keys = 0;
  const conversion = createConversion({
    call: () => next(calls, call()),
    estimate: (mode) => (seen.modes.push(mode), next(estimates, estimate())),
    convert: (body, key) => (seen.sent.push([key, body]), next(receipts)),
    now: () => world.now,
    top: () => world.top,
  }, 'call_1', () => `k${++keys}`, {
    isActive: () => world.isFocused && world.session === 'sid_1', // useLive와 같은 기준이다
    onChange: () => void seen.changes++,
    onConverted: (id) => void seen.converted.push(id),
  }, isOpen);
  conversion.follow(4);
  return { conversion, world, seen };
}

async function agreed(answers: Answers) {
  const screen = open(answers);
  await screen.conversion.ask();
  screen.conversion.agree(true);
  assert.equal(screen.conversion.canSubmit(), true);
  return screen;
}

function later<T>() {
  let done!: (value: T) => void;
  const answer = new Promise<T>((resolve) => { done = resolve; });
  return { answer, done };
}

test('경로는 호출 ID를 인코딩하고 전환에만 키를 붙인다', async () => {
  const sent: unknown[][] = [];
  const pool = createPoolApi({ request: async (...args: unknown[]) => void sent.push(args) } as never);
  const body = { target_mode: 'SOLO', confirmed_fare_estimate_krw: 12000, quote_id: QUOTES[0] } as const;
  await pool.readCall('a/b');
  await pool.estimateConversion('a/b', 'SOLO');
  await pool.convert('a/b', body, 'k1');
  assert.deepEqual(sent, [
    ['GET', '/customer/calls/a%2Fb'],
    ['GET', '/customer/calls/a%2Fb/conversion-estimates?target_mode=SOLO'],
    ['POST', '/customer/calls/a%2Fb/conversions', { body, idempotencyKey: 'k1' }],
  ]);
});

test('배차가 이어지기 전에는 금액만 보여 주고, 동의하거나 보내지 못한다', async () => {
  assert.equal(CAN_SUBMIT, false);
  const { conversion, seen } = open({}, CAN_SUBMIT);
  await conversion.ask();
  assert.equal(conversion.get().quote?.estimate.total_fare_estimate_krw, 12000);
  conversion.agree(true);
  await conversion.submit();
  assert.deepEqual([conversion.get().isAgreed, conversion.canSubmit(), seen.sent], [false, false, []]);
});

test('인원으로 바꿀 방식을 정한다', async () => {
  assert.deepEqual([0, 1, 2, 3].map(targetOf), [null, 'SOLO', 'PARTY_ONLY', null]);
  const party = open({ calls: [call({ headcount: 2 })], estimates: [estimate(PARTY)] });
  await party.conversion.ask();
  assert.deepEqual([party.seen.modes, party.conversion.get().quote?.estimate.my_fare_estimate_krw], [['PARTY_ONLY'], 7000]);
  const three = open({ calls: [call({ headcount: 3 })] });
  await three.conversion.ask();
  assert.deepEqual([three.seen.modes, three.conversion.get().notice], [[], NOTICE.unsupported]);
});

test('금액이나 경로가 맞지 않는 견적은 보여 주지 않는다', async () => {
  assert.equal(isEstimateOf(estimate(), 'SOLO'), true);
  assert.equal(isEstimateOf(estimate(PARTY), 'PARTY_ONLY'), true);
  const wrong: [Partial<ConversionEstimate>, TargetMode][] = [
    [{}, 'PARTY_ONLY'], [{ my_fare_estimate_krw: 7000 }, 'SOLO'], [{ route_plan_id: 'rtp_1' }, 'SOLO'], [{ ...PARTY, route_plan_id: null }, 'PARTY_ONLY'],
    [{ ...PARTY, my_fare_estimate_krw: 12001 }, 'PARTY_ONLY'], [{ total_fare_estimate_krw: -1, my_fare_estimate_krw: -1 }, 'SOLO'], [{ quote_id: 'q_1' }, 'SOLO'],
    [{ expires_at: '곧' }, 'SOLO'],
  ];
  for (const [change, mode] of wrong) assert.equal(isEstimateOf(estimate(change), mode), false, JSON.stringify(change));
  const { conversion } = open({ estimates: [estimate({ quote_id: 'q_1' })] });
  await conversion.ask();
  assert.deepEqual([conversion.get().quote, conversion.get().busy, conversion.get().error !== ''], [null, false, true]);
});

test('동의해야 보내고, 화면에 보인 총액과 견적을 그대로 보낸다', async () => {
  const { conversion, seen } = open({ calls: [call({ headcount: 2 })], estimates: [estimate(PARTY)], receipts: [receipt({ mode: 'PARTY_ONLY' })] });
  await conversion.ask();
  await conversion.submit();
  assert.deepEqual(seen.sent, []);
  conversion.agree(true);
  await conversion.submit();
  assert.deepEqual(seen.sent, [['k1', { target_mode: 'PARTY_ONLY', route_plan_id: 'rtp_1', confirmed_fare_estimate_krw: 12000, quote_id: QUOTES[0] }]]);
  assert.deepEqual([seen.converted, conversion.get().isUnconfirmed, conversion.get().quote], [['call_2'], false, null]);
});

test('순번이 바뀌거나 배정돼 바꿀 수 없게 되면 견적과 동의를 거둔다', async () => {
  for (const versions of [[5], [null], [null, 5]]) { // 화면은 새 순번을 알리기 전에 null을 거친다
    const { conversion, seen } = await agreed({});
    versions.forEach((version) => conversion.follow(version));
    const { quote, isAgreed, notice } = conversion.get();
    assert.deepEqual([quote, isAgreed, notice], [null, false, NOTICE.dropped]);
    conversion.follow(4); // 같은 순번으로 돌아와도 되살아나지 않는다
    await conversion.submit();
    assert.deepEqual([conversion.canSubmit(), seen.sent], [false, []]);
  }
});

test('다른 화면이 더 높은 순번을 보았거나 견적이 끝났거나 서버 시각을 모르면 보내지 않는다', async () => {
  for (const change of [{ top: 5 }, { now: NOW + 60_000 }, { now: null }]) {
    const { conversion, world, seen } = await agreed({});
    Object.assign(world, change);
    await conversion.submit();
    assert.deepEqual([conversion.canSubmit(), seen.sent], [false, []], JSON.stringify(change));
  }
  const { conversion, world } = await agreed({});
  world.now = NOW + 59_999;
  assert.equal(conversion.canSubmit(), true);
});

test('기다리는 사이 호출이 바뀌었으면 늦게 온 상세와 견적을 쓰지 않는다', async () => {
  const slowCall = later<ConvertedCall>();
  const first = open({ calls: [slowCall.answer] });
  const asking = first.conversion.ask();
  first.conversion.follow(5);
  slowCall.done(call());
  await asking;
  assert.deepEqual([first.seen.modes, first.conversion.get().quote, first.conversion.get().busy], [[], null, false]);

  const slowEstimate = later<ConversionEstimate>();
  const second = open({ estimates: [slowEstimate.answer] });
  const waiting = second.conversion.ask();
  await new Promise((done) => setTimeout(done, 5));
  second.conversion.follow(null);
  slowEstimate.done(estimate());
  await waiting;
  assert.deepEqual([second.seen.modes, second.conversion.get().quote, second.conversion.get().busy], [['SOLO'], null, false]);
});

test('상세가 보던 호출과 다르면 견적을 묻지 않고 다시 조회하게 한다', async () => {
  for (const change of [{ state_version: 5 }, { call_id: 'call_9' }, { mode: 'SOLO' }]) {
    const { conversion, seen } = open({ calls: [call(change)] });
    await conversion.ask();
    assert.deepEqual([seen.modes, seen.changes, conversion.get().notice], [[], 1, NOTICE.dropped], JSON.stringify(change));
  }
});

test('금액이 올랐다고 답하면 새 견적을 보여 주고 다시 동의를 받아 새 키로 보낸다', async () => {
  const raised = estimate({ total_fare_estimate_krw: 15000, my_fare_estimate_krw: 15000, quote_id: QUOTES[1] });
  const { conversion, seen } = await agreed({ estimates: [estimate(), raised], receipts: [failed(409, 'FARE_ESTIMATE_CHANGED'), receipt()] });
  await conversion.submit();
  const { quote, isAgreed, isUnconfirmed, notice, error } = conversion.get();
  assert.deepEqual([quote?.estimate, isAgreed, isUnconfirmed, notice, error], [raised, false, false, NOTICE.raised, '']);
  await conversion.submit();
  assert.equal(seen.sent.length, 1, '앞의 동의로 새 금액을 보내지 않는다');
  conversion.agree(true);
  await conversion.submit();
  assert.deepEqual(seen.sent.map(([key, body]) => [key, body.quote_id, body.confirmed_fare_estimate_krw]), [['k1', QUOTES[0], 12000], ['k2', QUOTES[1], 15000]]);
  assert.deepEqual(seen.converted, ['call_2']);
});

test('결과를 모르면 원호출이 끝나고 견적이 만료돼도 처음 키와 본문으로 다시 묻는다', async () => {
  const { conversion, world, seen } = await agreed({ receipts: [failed(0), failed(503), receipt()] });
  await conversion.submit();
  assert.deepEqual([conversion.get().isUnconfirmed, conversion.get().error, seen.changes], [true, '안내', 1]);
  conversion.follow(null);
  world.top = 6;
  world.now = NOW + 600_000;
  await conversion.resend();
  assert.equal(conversion.get().isUnconfirmed, true);
  await conversion.resend();
  assert.equal(seen.sent.length, 3);
  assert.ok(seen.sent.every(([key, body]) => key === 'k1' && body === seen.sent[0][1]));
  assert.deepEqual([seen.converted, conversion.get().isUnconfirmed], [['call_2'], false]);
  await conversion.resend();
  assert.equal(seen.sent.length, 3, '끝난 전환은 다시 보내지 않는다');
});

test('결과를 모르는 전환이 있으면 새 견적이나 새 전환을 시작하지 않는다', async () => {
  const { conversion, seen } = await agreed({ receipts: [failed(0)] });
  await conversion.submit();
  await conversion.ask();
  conversion.agree(true);
  await conversion.submit();
  assert.deepEqual([seen.modes.length, seen.sent.length, conversion.get().quote], [1, 1, null]);
});

test('이 호출에서 이어졌는지 알 수 없는 응답은 성공으로 보지 않는다', async () => {
  for (const change of [{ call_id: 'call_1' }, { call_id: '../me' }, { previous_call_id: 'call_9' }, { mode: 'PARTY_ONLY' }, { status: 'CANCELED' }]) {
    const { conversion, seen } = await agreed({ receipts: [receipt(change)] });
    await conversion.submit();
    assert.deepEqual([seen.converted, conversion.get().isUnconfirmed], [[], true], JSON.stringify(change));
  }
});

// 결과를 기다리다 혜택 화면으로 갔고, 그사이 답이 왔다
async function away(answer: ConversionReceipt | Error, ...rest: Answer<ConversionReceipt>[]) {
  const slow = later<ConversionReceipt | Error>();
  const answered = slow.answer.then((value) => {
    if (value instanceof Error) throw value;
    return value;
  });
  const screen = await agreed({ receipts: [answered, ...rest] });
  const sending = screen.conversion.submit();
  screen.world.isFocused = false;
  slow.done(answer);
  await sending;
  assert.deepEqual(screen.seen.converted, [], '떠난 화면에서는 이동하지 않는다');
  return screen;
}

test('떠난 사이 전환이 끝나면 돌아왔을 때 새 호출을 한 번만 연다', async () => {
  const { conversion, world, seen } = await away(receipt());
  assert.deepEqual([conversion.get().isUnconfirmed, conversion.get().quote, conversion.get().busy], [false, null, false]);
  conversion.resume();
  assert.deepEqual(seen.converted, [], '아직 돌아오지 않았다');
  world.isFocused = true;
  await conversion.ask();
  assert.equal(seen.modes.length, 1, '이미 끝난 호출의 새 견적을 묻지 않는다');
  conversion.resume();
  conversion.resume();
  assert.deepEqual([seen.converted, seen.sent.length], [['call_2'], 1]);
});

test('보던 중에 끝난 전환은 바로 열고, 화면에 다시 돌아와도 또 열지 않는다', async () => {
  const { conversion, world, seen } = await agreed({ receipts: [receipt()] });
  await conversion.submit();
  assert.deepEqual(seen.converted, ['call_2']);
  world.isFocused = false;
  world.isFocused = true;
  conversion.resume();
  assert.deepEqual(seen.converted, ['call_2']);
});

test('떠난 사이 다른 계정으로 로그인하면 돌아와도 앞 계정의 새 호출을 열지 않는다', async () => {
  const { conversion, world, seen } = await away(receipt());
  Object.assign(world, { isFocused: true, session: 'sid_2' });
  conversion.resume();
  assert.deepEqual(seen.converted, []);
});

test('떠난 사이 결과를 모르게 되면 열지 않고, 돌아와 처음 키와 본문으로 다시 물어 한 번만 연다', async () => {
  for (const unknown of [failed(0), failed(503), receipt({ previous_call_id: 'call_9' })]) {
    const { conversion, world, seen } = await away(unknown, receipt());
    world.isFocused = true;
    conversion.resume();
    assert.deepEqual([seen.converted, conversion.get().isUnconfirmed], [[], true]);
    await conversion.resend();
    conversion.resume();
    assert.deepEqual([seen.converted, conversion.get().isUnconfirmed], [['call_2'], false]);
    assert.deepEqual(seen.sent.map(([key]) => key), ['k1', 'k1']);
    assert.equal(seen.sent[1][1], seen.sent[0][1]);
  }
});

test('거절되면 기록을 지우고 알리며, 답을 기다리는 동안 두 번 보내지 않는다', async () => {
  const slow = later<ConversionReceipt>();
  const twice = await agreed({ receipts: [slow.answer] });
  const sending = twice.conversion.submit();
  await twice.conversion.submit();
  await twice.conversion.resend();
  slow.done(receipt());
  await sending;
  assert.deepEqual([twice.seen.sent.length, twice.seen.converted], [1, ['call_2']]);

  for (const status of [403, 404, 409]) {
    const { conversion, seen } = await agreed({ receipts: [failed(status)] });
    await conversion.submit();
    const { quote, isUnconfirmed, busy, error } = conversion.get();
    assert.deepEqual([quote, isUnconfirmed, busy, error, seen.changes], [null, false, false, '안내', 1], String(status));
  }
});
