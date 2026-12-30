import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createApi } from '../../../../packages/shared/src/api.ts';
import { createPoolApi, type ConversionBody, type ConversionEstimate, type ConversionReceipt, type ConvertedCall, type TargetMode } from './api.ts';
import type { Comparison, ComparisonBasis, ComparisonSource, Offer } from './comparison.ts';
import { CAN_SUBMIT, NOTICE, createConversion, isEstimateOf, targetOf } from './conversion.ts';

const NOW = Date.parse('2026-12-29T10:00:00Z');
const WAIT = '2026-12-29T10:10:00Z';
const QUOTES = ['a', 'b', 'c'].map((c) => `cq_${c.repeat(32)}`);
const failed = (status: number, code = 'X') => Object.assign(new Error('안내'), { status, code });
const call = (change: Partial<ConvertedCall> = {}): ConvertedCall => ({
  call_id: 'call_1', mode: 'EXTERNAL_POOL', status: 'REQUESTED', trip_id: null, wait_limit_at: WAIT, state_version: 4, headcount: 1, ...change,
});
const estimate = (change: Partial<ConversionEstimate> = {}): ConversionEstimate => ({
  target_mode: 'SOLO', route_plan_id: null, route_version: null, total_fare_estimate_krw: 12000, my_fare_estimate_krw: 12000,
  calculated_at: '2026-12-29T10:00:00Z', quote_id: QUOTES[0], expires_at: '2026-12-29T10:01:00Z', ...change,
});
const PARTY = { target_mode: 'PARTY_ONLY', route_plan_id: 'rtp_1', route_version: 2, my_fare_estimate_krw: 7000 } as const;
const receipt = (change: Partial<ConversionReceipt> = {}): ConversionReceipt => ({
  previous_call_id: 'call_1', call_id: 'call_2', mode: 'SOLO', status: 'REQUESTED', ...change,
});

type Answer<T> = T | Error | Promise<T>;
type Answers = {
  calls?: Answer<ConvertedCall>[]; estimates?: Answer<ConversionEstimate>[]; receipts?: Answer<ConversionReceipt>[]; comparisons?: Answer<ComparisonSource>[];
};

// 4번 순번의 호출을 보고 있는 화면. 답은 준비한 순서대로 준다. comparisons를 줄 때만 비교 공급이 있다
function open({ calls = [], estimates = [], receipts = [], comparisons }: Answers = {}, isOpen = true) {
  const world = { now: NOW as number | null, top: 4, isFocused: true, session: 'sid_1' };
  const seen = {
    modes: [] as TargetMode[], sent: [] as [string, ConversionBody][], changes: 0, converted: [] as string[], compared: [] as ComparisonBasis[],
    canResend: [] as ((() => boolean) | undefined)[],
  };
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
    convert: (body, key, canResend) => (seen.sent.push([key, body]), seen.canResend.push(canResend), next(receipts)),
    compare: comparisons && ((basis) => (seen.compared.push(basis), next(comparisons))),
    now: () => world.now,
    top: () => world.top,
  }, 'call_1', () => `k${++keys}`, {
    isActive: () => world.isFocused && world.session === 'sid_1', // useLive와 같은 기준이다
    onChange: () => void seen.changes++,
    onConverted: (id) => void seen.converted.push(id),
  }, isOpen);
  conversion.follow(4, WAIT);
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
  const canResend = () => false;
  await pool.convert('a/b', body, 'k1', canResend);
  assert.deepEqual(sent[3][2], { body, idempotencyKey: 'k1', canResend });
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
    // 시간대가 없거나 달력에 없는 시각, 계산한 때를 모르거나 끝이 더 이른 견적
    [{ expires_at: '2026-12-29T10:01:00' }, 'SOLO'], [{ expires_at: '2027-02-30T10:01:00Z' }, 'SOLO'], [{ expires_at: '2026-12-29' }, 'SOLO'],
    [{ calculated_at: undefined }, 'SOLO'], [{ calculated_at: null as never }, 'SOLO'], [{ calculated_at: '' }, 'SOLO'],
    [{ calculated_at: '2026-12-29T10:00:00' }, 'SOLO'], [{ calculated_at: '2026-12-29T10:01:01Z' }, 'SOLO'],
    [{ calculated_at: '2026-12-29T10:00:00+00:00', expires_at: '2026-12-29T10:01:00+09:00' }, 'SOLO'],
    [{ ...PARTY, route_version: 0 }, 'PARTY_ONLY'], [{ ...PARTY, route_plan_id: ' ' }, 'PARTY_ONLY'], [{ quote_id: ' ' }, 'SOLO'],
  ];
  assert.equal(isEstimateOf(estimate({ calculated_at: '2026-12-29T10:00:00.123456Z', expires_at: '2026-12-29T19:01:00.5+09:00' }), 'SOLO'), true);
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
  const changes: object[] = [
    { state_version: 5 }, { call_id: 'call_9' }, { mode: 'SOLO' }, { status: 'CANCELED' }, { status: 'PROVISIONAL' }, { status: 'CONFIRMED', trip_id: 'trip_1' },
    { status: undefined }, { trip_id: 'trip_1' }, { trip_id: '' }, { trip_id: undefined }, { wait_limit_at: '2026-12-29T10:10:01Z' }, { wait_limit_at: null },
    { wait_limit_at: '2026-12-29T10:10:00' },
  ];
  for (const change of changes) {
    const { conversion, seen } = open({ calls: [call(change), call(change)], comparisons: [] });
    await conversion.ask();
    assert.deepEqual([seen.modes, seen.changes, conversion.get().notice], [[], 1, NOTICE.dropped], JSON.stringify(change));
    await conversion.compare();
    assert.deepEqual([seen.compared, seen.changes, conversion.get().comparison.type], [[], 2, 'IDLE'], JSON.stringify(change));
  }
  const same = open({ calls: [call({ wait_limit_at: '2026-12-29T19:10:00.000+09:00' })] });
  await same.conversion.ask();
  assert.deepEqual([same.seen.modes, same.seen.changes], [['SOLO'], 0], '같은 시각이면 표기가 달라도 같은 마감이다');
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

// 여기부터 비교와 동의의 수명. 비교 공급은 시험에서만 넣는다
const offer = (change: Partial<Offer> = {}): Offer => ({
  mode: 'SOLO', fareKrw: 12000, seconds: 900, expiresAt: '2026-12-29T10:01:00Z', basisId: 'basis_1', headcount: 1, routePlanId: null, routeVersion: null, ...change,
});
const comparison = (change: Partial<ComparisonSource> = {}): ComparisonSource => ({
  callId: 'call_1', version: 4, waitLimitAt: WAIT, current: { ...offer(), mode: 'EXTERNAL_POOL', fareKrw: 9000, seconds: 1200 }, options: [offer()], ...change,
});
const tick = () => new Promise((done) => setTimeout(done, 5));
const typeOf = ({ conversion }: ReturnType<typeof open>) => conversion.get().comparison.type;

async function compared(answers: Answers = {}, isOpen = true) {
  const screen = open({ comparisons: [comparison()], ...answers }, isOpen);
  await screen.conversion.compare();
  const { comparison: state } = screen.conversion.get();
  assert.equal(state.type, 'READY');
  return { ...screen, value: (state as { value: Comparison }).value };
}

test('비교 공급이 없으면 비교는 아무것도 하지 않고 금액 조회만 된다', async () => {
  const screen = open({}, CAN_SUBMIT);
  assert.equal(screen.conversion.hasComparison, false);
  await screen.conversion.compare();
  assert.deepEqual([typeOf(screen), screen.conversion.get().busy], ['IDLE', false]);
  await screen.conversion.ask();
  assert.deepEqual([screen.seen.modes, screen.conversion.get().quote?.estimate.quote_id], [['SOLO'], QUOTES[0]]);
});

test('비교에서 고르면 그 방식의 견적만 한 번 조회하고, 전환은 보내지 않는다', async () => {
  for (const isOpen of [CAN_SUBMIT, true]) {
    const screen = await compared({}, isOpen);
    const { conversion, seen, value } = screen;
    assert.deepEqual(seen.compared, [{ callId: 'call_1', version: 4, headcount: 1, target: 'SOLO', waitLimitAt: WAIT }]);
    await conversion.pick(value, 'PARTY_ONLY');
    assert.deepEqual(seen.modes, [], '비교에 없는 방식은 고를 수 없다');
    await Promise.all([conversion.pick(value, 'SOLO'), conversion.pick(value, 'SOLO')]);
    await conversion.pick(value, 'SOLO');
    const { quote, isAgreed, notice, busy } = conversion.get();
    assert.deepEqual([seen.modes, seen.sent, typeOf(screen)], [['SOLO'], [], 'IDLE']);
    assert.deepEqual([quote?.estimate, quote?.headcount, isAgreed, notice, busy], [estimate(), 1, false, '', false]);
  }
});

test('견적이 비교와 다르면 알리고, 새 견적에 동의해야 보낸다', async () => {
  const raised = estimate({ total_fare_estimate_krw: 13000, my_fare_estimate_krw: 13000 });
  const { conversion, seen, value } = await compared({ estimates: [raised], receipts: [receipt()] });
  await conversion.pick(value, 'SOLO');
  assert.deepEqual([conversion.get().notice, conversion.get().isAgreed], [NOTICE.changed, false]);
  await conversion.submit();
  assert.deepEqual(seen.sent, []);
  conversion.agree(true);
  await conversion.submit();
  assert.deepEqual(seen.sent.map(([, body]) => body.confirmed_fare_estimate_krw), [13000]);

  const plan = { headcount: 2, routePlanId: 'rtp_1', routeVersion: 2 };
  const party = await compared({
    calls: [call({ headcount: 2 }), call({ headcount: 2 })], estimates: [estimate({ ...PARTY, route_version: 3 })],
    comparisons: [comparison({ current: { ...comparison().current, ...plan }, options: [offer({ mode: 'PARTY_ONLY', ...plan })] })],
  });
  await party.conversion.pick(party.value, 'PARTY_ONLY');
  assert.equal(party.conversion.get().notice, NOTICE.changed, '금액이 같아도 경로가 바뀌면 알린다');
});

test('바꿀 방식이 없는 것과 비교하지 못한 것을 나누고, 어느 쪽이든 금액은 볼 수 있다', async () => {
  const cases: [Answer<ComparisonSource>, string][] = [
    [comparison({ options: [] }), 'EMPTY'], [failed(503), 'ERROR'], [comparison({ version: 5 }), 'ERROR'], [comparison({ options: [offer({ seconds: 0 })] }), 'ERROR'],
  ];
  for (const [answer, type] of cases) {
    const screen = open({ comparisons: [answer, comparison()] });
    await screen.conversion.compare();
    assert.deepEqual([typeOf(screen), screen.conversion.get().busy, screen.conversion.get().error], [type, false, '']);
    await screen.conversion.compare();
    assert.equal(typeOf(screen), 'READY', '다시 비교할 수 있다');
    await screen.conversion.ask();
    assert.deepEqual([screen.conversion.get().quote?.estimate.quote_id, typeOf(screen)], [QUOTES[0], 'IDLE']);
  }
  const late = open({ comparisons: [comparison({ options: [offer({ expiresAt: '2026-12-29T10:00:00Z' })] })] });
  await late.conversion.compare();
  assert.deepEqual([typeOf(late), late.conversion.get().notice], ['IDLE', NOTICE.expired], '받았을 때 이미 끝난 비교는 보여 주지 않는다');
});

test('같은 순번으로 돌아와도 앞의 비교는 답, 오류, 마무리 모두 새 비교에 섞이지 않는다', async () => {
  for (const answer of [() => comparison({ options: [] }), () => Promise.reject(failed(503))]) {
    const [old, fresh] = [later<ComparisonSource>(), later<ComparisonSource>()];
    const screen = open({ comparisons: [old.answer, fresh.answer] });
    const { conversion, seen } = screen;
    const first = conversion.compare();
    await tick();
    conversion.follow(null);
    conversion.follow(4, WAIT);
    assert.deepEqual([typeOf(screen), conversion.get().busy], ['IDLE', false]);
    const second = conversion.compare();
    await tick();
    old.done(answer() as ComparisonSource);
    await first;
    assert.deepEqual([typeOf(screen), conversion.get().busy, seen.changes], ['LOADING', true, 0]);
    fresh.done(comparison());
    await second;
    assert.deepEqual([typeOf(screen), conversion.get().busy], ['READY', false]);
  }
});

test('같은 순번으로 돌아와도 앞의 견적은 답, 오류, 마무리 모두 새 견적에 섞이지 않는다', async () => {
  for (const answer of [() => estimate(), () => Promise.reject(failed(503))]) {
    const [old, fresh] = [later<ConversionEstimate>(), later<ConversionEstimate>()];
    const { conversion, seen } = open({ estimates: [old.answer, fresh.answer] });
    const first = conversion.ask();
    await tick();
    conversion.follow(null);
    conversion.follow(4, WAIT);
    const second = conversion.ask();
    await tick();
    old.done(answer() as ConversionEstimate);
    await first;
    assert.deepEqual([conversion.get().quote, conversion.get().error, conversion.get().busy, seen.changes], [null, '', true, 0]);
    fresh.done(estimate({ quote_id: QUOTES[1] }));
    await second;
    assert.deepEqual([conversion.get().quote?.estimate.quote_id, conversion.get().busy], [QUOTES[1], false]);
  }
});

test('순번이나 최초 대기 마감이 바뀌면 비교를 거둔다', async () => {
  for (const [version, wait] of [[null, null], [5, WAIT], [4, '2026-12-29T10:15:00Z']] as const) {
    const screen = await compared();
    screen.conversion.follow(version, wait);
    assert.deepEqual([typeOf(screen), screen.conversion.get().notice], ['IDLE', NOTICE.dropped]);
    screen.conversion.follow(4, WAIT);
    await screen.conversion.pick(screen.value, 'SOLO');
    assert.deepEqual(screen.seen.modes, []);
  }
});

test('고르는 순간 기한, 순번, 초점, 로그인을 다시 본다', async () => {
  for (const change of [{ now: NOW + 60_000 }, { now: null }, { top: 5 }, { isFocused: false }, { session: 'sid_2' }]) {
    const screen = await compared();
    Object.assign(screen.world, change);
    await screen.conversion.pick(screen.value, 'SOLO');
    assert.deepEqual([screen.seen.modes, screen.conversion.get().quote], [[], null], JSON.stringify(change));
    if ('now' in change) assert.deepEqual([typeOf(screen), screen.conversion.get().notice], ['IDLE', NOTICE.expired]);
  }
});

test('화면을 떠나면 순번이 그대로여도 비교, 견적, 동의, 늦은 답을 버린다', async () => {
  const first = await compared();
  first.conversion.leave();
  assert.deepEqual([typeOf(first), first.conversion.get().notice], ['IDLE', NOTICE.left]);

  const { conversion, seen } = await agreed({});
  const { quote } = conversion.get();
  conversion.leave();
  conversion.follow(4, WAIT);
  conversion.agree(true, quote);
  await conversion.submit(quote);
  assert.deepEqual([conversion.get().quote, conversion.get().isAgreed, seen.sent], [null, false, []]);

  const slow = later<ConversionEstimate>();
  const third = open({ estimates: [slow.answer] });
  const asking = third.conversion.ask();
  await tick();
  third.conversion.leave();
  slow.done(estimate());
  await asking;
  assert.deepEqual([third.conversion.get().quote, third.conversion.get().busy], [null, false]);
});

test('떠나거나 순번이 바뀌어도 보낸 전환의 진행과 재확인은 남고, 다른 로그인으로는 보내지 않는다', async () => {
  const slow = later<ConversionReceipt>();
  const { conversion, world, seen } = await agreed({ receipts: [slow.answer, receipt()] });
  const sending = conversion.submit();
  conversion.leave();
  conversion.follow(null);
  assert.deepEqual([conversion.get().busy, conversion.get().isUnconfirmed], [true, true]);
  slow.done(Promise.reject(failed(0)) as never);
  await sending;
  assert.deepEqual([conversion.get().busy, conversion.get().isUnconfirmed], [false, true]);
  world.session = 'sid_2';
  await conversion.resend();
  assert.equal(seen.sent.length, 1);
  world.session = 'sid_1';
  await conversion.resend();
  assert.deepEqual([seen.sent.map(([key]) => key), seen.sent[1][1] === seen.sent[0][1], seen.converted], [['k1', 'k1'], true, ['call_2']]);
});

test('앞서 그린 견적의 버튼은 새 견적에 동의하거나 보내거나 다시 묻지 못한다', async () => {
  const { conversion, seen } = await agreed({ estimates: [estimate(), estimate({ quote_id: QUOTES[1] })] });
  const { quote: old } = conversion.get();
  await conversion.ask(old);
  const { quote } = conversion.get();
  assert.deepEqual([quote?.estimate.quote_id, conversion.get().isAgreed], [QUOTES[1], false]);
  conversion.agree(true, old);
  assert.equal(conversion.get().isAgreed, false);
  conversion.agree(true, quote);
  conversion.agree(false, old);
  await conversion.submit(old);
  await conversion.ask(old);
  await conversion.ask(null);
  assert.deepEqual([conversion.get().quote, conversion.get().isAgreed, seen.sent, seen.modes.length], [quote, true, [], 2]);
});

test('동의는 철회할 수 있고, 기한이 지나 사라진 동의는 시계가 되돌아가도 되살아나지 않는다', async () => {
  const first = await agreed({});
  first.conversion.agree(false);
  await first.conversion.submit();
  assert.deepEqual([first.conversion.canSubmit(), first.seen.sent], [false, []]);

  const { conversion, world, seen } = await agreed({});
  world.now = NOW + 60_000;
  conversion.expire();
  assert.deepEqual([conversion.get().isAgreed, conversion.get().quote !== null], [false, true]);
  world.now = NOW;
  await conversion.submit();
  assert.deepEqual([conversion.canSubmit(), seen.sent], [false, []]);
});

test('보여 준 견적은 받은 객체가 나중에 바뀌어도 그대로다', async () => {
  const mutable = estimate();
  const { conversion, seen } = await agreed({ estimates: [mutable], receipts: [receipt()] });
  mutable.total_fare_estimate_krw = 1;
  assert.ok(Object.isFrozen(conversion.get().quote) && Object.isFrozen(conversion.get().quote?.estimate));
  await conversion.submit();
  assert.equal(seen.sent[0][1].confirmed_fare_estimate_krw, 12000);
});

test('견적이 최초 대기 마감보다 길어도 마감 정각부터는 동의하거나 보내지 못한다', async () => {
  const soon = '2026-12-29T10:00:30Z';
  const { conversion, world, seen } = open({ calls: [call({ wait_limit_at: soon })] });
  conversion.follow(4, soon);
  await conversion.ask();
  assert.deepEqual([conversion.get().quote?.endsAt, conversion.get().quote?.waitLimitAt], [soon, soon]);
  conversion.agree(true);
  world.now = NOW + 29_999;
  conversion.expire();
  assert.deepEqual([conversion.canSubmit(), conversion.get().isAgreed, conversion.get().isExpired], [true, true, false]);
  world.now = NOW + 30_000;
  await conversion.submit();
  assert.deepEqual([conversion.canSubmit(), conversion.get().isAgreed, conversion.get().isExpired, seen.sent], [false, false, true, []]);

  const usual = await agreed({});
  assert.equal(usual.conversion.get().quote?.endsAt, '2026-12-29T10:01:00Z', '견적이 먼저 끝나면 견적의 기한을 쓴다');
});

test('받았을 때 이미 끝났거나 서버 시각을 모르면 견적을 보여 주지 않는다', async () => {
  for (const [now, change] of [
    [NOW, { calculated_at: '2026-12-29T09:59:00Z', expires_at: '2026-12-29T10:00:00Z' }], [NOW + 60_000, {}], [NOW + 600_000, {}], [null, {}],
  ] as const) {
    const { conversion, world } = open({ estimates: [estimate(change)] });
    world.now = now;
    await conversion.ask();
    assert.deepEqual([conversion.get().quote, conversion.get().notice, conversion.get().busy], [null, NOTICE.late, false], String(now));
    world.now = NOW;
    conversion.agree(true);
    assert.equal(conversion.get().isAgreed, false);
    await conversion.ask();
    assert.ok(conversion.get().quote, '다시 조회할 수 있다');
  }
});

test('끝났거나 시각을 모르던 때를 거친 견적은 시계가 돌아와도 다시 동의할 수 없다', async () => {
  for (const gone of [NOW + 60_000, null]) {
    // expire를 부르지 않아도, 버튼을 그리거나 누르며 한 번 본 것으로 충분하다
    for (const look of ['expire', 'canAgree', 'canSubmit', 'agree', 'submit'] as const) {
      const { conversion, world, seen } = await agreed({ estimates: [estimate(), estimate({ quote_id: QUOTES[1] })] });
      world.now = gone;
      if (look === 'agree') conversion.agree(true);
      else await conversion[look]();
      world.now = NOW;
      conversion.agree(true);
      await conversion.submit();
      assert.deepEqual([conversion.canAgree(), conversion.get().isAgreed, conversion.get().isExpired, seen.sent], [false, false, true, []], `${gone} ${look}`);
      await conversion.ask();
      conversion.agree(true);
      assert.deepEqual([conversion.get().quote?.estimate.quote_id, conversion.get().isExpired, conversion.canSubmit()], [QUOTES[1], false, true]);
    }
  }
});

test('다시 조회하거나 저장하기 시작하면 바로 버리고, 같은 순번으로 돌아와도 되살리지 않는다', async () => {
  const first = await agreed({});
  const { quote } = first.conversion.get();
  first.conversion.suspend();
  assert.deepEqual([first.conversion.get().quote, first.conversion.get().isAgreed, first.conversion.get().notice], [null, false, NOTICE.reloaded]);
  await first.conversion.ask();
  assert.deepEqual([first.seen.modes.length, first.conversion.get().busy], [1, false], '다시 조회하는 동안에는 묻지 않는다');
  first.conversion.follow(4, WAIT);
  first.conversion.agree(true, quote);
  await first.conversion.submit(quote);
  assert.deepEqual([first.conversion.get().quote, first.seen.sent], [null, []]);

  const second = await compared();
  second.conversion.suspend();
  second.conversion.follow(4, WAIT);
  await second.conversion.pick(second.value, 'SOLO');
  assert.deepEqual([typeOf(second), second.seen.modes], ['IDLE', []]);

  const slow = later<ConversionEstimate>();
  const third = open({ estimates: [slow.answer] });
  const asking = third.conversion.ask();
  await tick();
  third.conversion.suspend();
  third.conversion.follow(4, WAIT);
  slow.done(estimate());
  await asking;
  assert.deepEqual([third.conversion.get().quote, third.conversion.get().busy], [null, false], '앞서 시작한 조회의 답도 쓰지 않는다');
});

test('보낸 뒤 화면이 새로워졌으면 같은 순번이어도 앞의 409로 새 견적을 조회하지 않는다', async () => {
  const back = [
    (one: ReturnType<typeof open>['conversion']) => one.leave(), (one: ReturnType<typeof open>['conversion']) => one.follow(null),
    (one: ReturnType<typeof open>['conversion']) => one.suspend(),
  ];
  for (const go of back) {
    const slow = later<ConversionReceipt>();
    const { conversion, seen } = await agreed({ receipts: [slow.answer] });
    const sending = conversion.submit();
    go(conversion);
    conversion.follow(4, WAIT);
    slow.done(Promise.reject(failed(409, 'FARE_ESTIMATE_CHANGED')) as never);
    await sending;
    const { quote, notice, isUnconfirmed, busy } = conversion.get();
    assert.deepEqual([seen.modes.length, quote, notice, isUnconfirmed, busy], [1, null, NOTICE.raised, false, false], String(go));
    await conversion.ask();
    assert.equal(seen.modes.length, 2, '사용자가 누르면 조회한다');
  }
});

test('결과를 다시 물어 409를 받아도 처음 보낸 화면일 때만 새 견적을 조회한다', async () => {
  for (const isBack of [false, true]) {
    const { conversion, seen } = await agreed({ receipts: [failed(0), failed(409, 'FARE_ESTIMATE_CHANGED')] });
    await conversion.submit();
    if (isBack) {
      conversion.leave();
      conversion.follow(4, WAIT);
    }
    await conversion.resend();
    assert.deepEqual([seen.modes.length, conversion.get().quote !== null, conversion.get().isUnconfirmed], isBack ? [1, false, false] : [2, true, false]);
  }
});

test('처음 보낼 때만 다시 보내도 되는지 묻게 하고, 무엇이든 바뀌었으면 거절한다', async () => {
  type Screen = ReturnType<typeof open>;
  const changes: [string, (screen: Screen) => void][] = [
    ['기한', ({ world }) => { world.now = NOW + 60_000; }], ['시각 모름', ({ world }) => { world.now = null; }], ['순번', ({ world }) => { world.top = 5; }],
    ['초점', ({ world }) => { world.isFocused = false; }], ['로그인', ({ world }) => { world.session = 'sid_2'; }],
    ['떠남', ({ conversion }) => conversion.leave()], ['다시 조회', ({ conversion }) => conversion.suspend()],
    ['같은 순번으로 복귀', ({ conversion }) => { conversion.follow(null); conversion.follow(4, WAIT); }],
    ['마감', ({ conversion }) => conversion.follow(4, '2026-12-29T10:15:00Z')],
  ];
  for (const [name, change] of changes) {
    const slow = later<ConversionReceipt>();
    const screen = await agreed({ receipts: [slow.answer, receipt()] });
    const sending = screen.conversion.submit();
    const canResend = screen.seen.canResend[0]!;
    assert.equal(canResend(), true, name);
    change(screen);
    assert.equal(canResend(), false, name);
    slow.done(Promise.reject(failed(0)) as never);
    await sending;
    Object.assign(screen.world, { now: NOW, top: 4, isFocused: true, session: 'sid_1' });
    await screen.conversion.resend();
    assert.equal(screen.seen.canResend[1], undefined, '결과를 다시 묻는 것은 막지 않는다');
    assert.deepEqual([screen.seen.sent[1], screen.seen.converted], [screen.seen.sent[0], ['call_2']], name);
  }
});

// 실제 공용 클라이언트로 첫 전환이 401을 받고, 토큰을 갱신하는 사이 change가 일어난다
async function refreshed(change: (world: { now: number | null; top: number; isFocused: boolean }, leave: () => void) => void) {
  const world = { now: NOW as number | null, top: 4, isFocused: true };
  const [asked, renewed] = [later<void>(), later<void>()];
  const posts: [string, string, string][] = [];
  const send = async (url: string, init: { headers: Record<string, string>; body: string }) => {
    const reply = (status: number, data: unknown, error: string | null = null) => ({
      ok: status < 400, status, json: async () => ({ timestamp: '2026-12-29T10:00:00Z', data, error, message: '안내' }),
    });
    if (url.endsWith('/auth/tokens')) {
      asked.done();
      await renewed.answer;
      return reply(200, { access_token: 'new', refresh_token: 'r2' });
    }
    posts.push([init.headers.Authorization, init.headers['Idempotency-Key'], init.body]);
    return init.headers.Authorization === 'Bearer new' ? reply(200, receipt()) : reply(401, null, 'UNAUTHORIZED');
  };
  const api = createApi({ app: 'customer', baseUrl: '', store: { read: async () => null, write: async () => {} }, fetch: send as never });
  await api.setTokens({ access_token: 'old', refresh_token: 'r1' });
  const pool = createPoolApi(api);
  const converted: string[] = [];
  const conversion = createConversion({
    call: async () => call(), estimate: async () => estimate(), convert: (body, key, canResend) => pool.convert('call_1', body, key, canResend),
    now: () => world.now, top: () => world.top,
  }, 'call_1', () => 'k1', { isActive: () => world.isFocused, onChange: () => {}, onConverted: (id) => void converted.push(id) }, true);
  conversion.follow(4, WAIT);
  await conversion.ask();
  conversion.agree(true);
  const sending = conversion.submit();
  await asked.answer;
  change(world, conversion.leave);
  renewed.done();
  await sending;
  return { posts, converted, state: conversion.get() };
}

test('첫 전환이 401이면 토큰을 갱신한 뒤 그대로일 때만 같은 키와 본문으로 한 번 더 보낸다', async () => {
  const same = await refreshed(() => {});
  assert.deepEqual(same.posts.map(([token, key]) => [token, key]), [['Bearer old', 'k1'], ['Bearer new', 'k1']]);
  assert.deepEqual([same.posts[1][2], same.converted], [same.posts[0][2], ['call_2']]);
  const changes: Parameters<typeof refreshed>[0][] = [
    (world) => { world.now = NOW + 60_000; }, (world) => { world.now = null; }, (world) => { world.top = 5; }, (world) => { world.isFocused = false; },
    (_, leave) => leave(),
  ];
  for (const change of changes) {
    const { posts, converted, state } = await refreshed(change);
    assert.deepEqual([posts.length, converted, state.isUnconfirmed, state.busy, state.notice, state.error], [1, [], false, false, NOTICE.unsent, ''], String(change));
  }
});

test('바꿀 방식이 없다는 답도 기한을 남기고, 기한이 지나거나 화면이 바뀌면 버린다', async () => {
  const empty = () => comparison({ options: [], current: { ...comparison().current, expiresAt: '2026-12-29T10:00:40Z' } });
  const screen = open({ comparisons: [empty(), empty()] });
  const { conversion, world } = screen;
  await conversion.compare();
  const { comparison: state } = conversion.get();
  assert.ok(state.type === 'EMPTY' && state.value.endsAt === '2026-12-29T10:00:40Z');
  world.now = NOW + 39_999;
  conversion.expire();
  assert.equal(typeOf(screen), 'EMPTY');
  world.now = NOW + 40_000;
  conversion.expire();
  assert.deepEqual([typeOf(screen), conversion.get().notice], ['IDLE', NOTICE.expired]);
  world.now = NOW;
  conversion.expire();
  assert.equal(typeOf(screen), 'IDLE');
  await conversion.compare();
  assert.equal(typeOf(screen), 'EMPTY');
  conversion.leave();
  assert.deepEqual([typeOf(screen), conversion.get().notice], ['IDLE', NOTICE.left]);
});

test('앞서 그린 화면의 닫기와, 견적도 비교도 없던 화면의 버튼은 새 화면에 쓰지 않는다', async () => {
  const { conversion, seen } = open({ comparisons: [comparison(), comparison()], estimates: [estimate(), estimate({ quote_id: QUOTES[1] })] });
  const idle = conversion.get();
  conversion.follow(null);
  conversion.follow(4, WAIT);
  await conversion.ask(null, idle);
  await conversion.compare(idle.comparison, idle);
  assert.deepEqual([seen.modes, seen.compared, conversion.get().busy], [[], [], false], '같은 순번으로 돌아온 화면도 새 화면이다');

  await conversion.ask(null, conversion.get());
  const old = conversion.get();
  await conversion.ask(old.quote, old);
  const { quote } = conversion.get();
  conversion.close(old.quote, old);
  conversion.close(null, idle);
  assert.equal(conversion.get().quote, quote, '새 견적을 닫지 않는다');
  conversion.close(quote, conversion.get());
  assert.equal(conversion.get().quote, null);

  const now = conversion.get();
  await Promise.all([conversion.ask(null, now), conversion.ask(null, now), conversion.compare(now.comparison, now)]);
  assert.deepEqual([seen.modes.length, seen.compared.length], [3, 0], '한 화면에서는 한 번만 받는다');
});

test('같은 화면에서 여러 번 눌러도 전환과 재확인은 한 번씩만 보낸다', async () => {
  const { conversion, seen } = await agreed({ receipts: [failed(0), failed(0), receipt()] });
  const ready = conversion.get();
  await Promise.all([conversion.submit(ready.quote, ready), conversion.submit(ready.quote, ready)]);
  assert.equal(seen.sent.length, 1);
  const unknown = conversion.get();
  await Promise.all([conversion.resend(unknown), conversion.resend(unknown)]);
  await conversion.resend(unknown);
  assert.equal(seen.sent.length, 2, '답을 받은 뒤에도 앞의 버튼은 다시 쓰지 않는다');
  await conversion.resend(conversion.get());
  assert.deepEqual([seen.sent.length, seen.converted, new Set(seen.sent.map(([key]) => key)).size], [3, ['call_2'], 1]);
});
