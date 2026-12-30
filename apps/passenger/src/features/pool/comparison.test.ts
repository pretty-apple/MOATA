import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  comparisonOf, comparisonRows, deadlineText, durationText, isSameTime, routeCode, routeText, timeOf, type ComparisonBasis, type ComparisonSource, type Offer,
} from './comparison.ts';

const WAIT = '2026-12-29T10:10:00Z';
const SOLO: ComparisonBasis = { callId: 'call_1', version: 4, headcount: 1, target: 'SOLO', waitLimitAt: WAIT };
const PARTY: ComparisonBasis = { ...SOLO, headcount: 2, target: 'PARTY_ONLY' };
const ROUTE = { headcount: 2, routePlanId: 'rtp_1', routeVersion: 2 };
const now = (change: object = {}): Offer<'EXTERNAL_POOL'> => ({
  mode: 'EXTERNAL_POOL', fareKrw: 9000, seconds: 1200, expiresAt: '2026-12-29T10:02:00Z', basisId: 'basis_1', headcount: 1, routePlanId: null, routeVersion: null, ...change,
});
const offer = (change: object = {}): Offer => ({ ...now(), mode: 'SOLO', fareKrw: 12000, seconds: 900, expiresAt: '2026-12-29T10:01:00Z', ...change });
const source = (change: object = {}): ComparisonSource => ({ callId: 'call_1', version: 4, waitLimitAt: WAIT, current: now(), options: [offer()], ...change });
const party = (change: object = {}): ComparisonSource => source({ current: now(ROUTE), options: [offer({ ...ROUTE, mode: 'PARTY_ONLY', ...change })] });

test('보던 호출의 비교만 받고, 가장 이른 기한을 끝으로 삼는다', () => {
  assert.equal(comparisonOf(source(), SOLO)?.endsAt, '2026-12-29T10:01:00Z');
  assert.equal(comparisonOf(source({ options: [] }), SOLO)?.endsAt, '2026-12-29T10:02:00Z');
  const late = { expiresAt: '2026-12-29T10:30:00Z' };
  assert.equal(comparisonOf(source({ current: now(late), options: [offer(late)] }), SOLO)?.endsAt, WAIT, '견적이 길어도 최초 대기 마감을 넘기지 않는다');
  assert.equal(comparisonOf(party(), PARTY)?.options[0].mode, 'PARTY_ONLY');
  assert.ok(comparisonOf(source({ waitLimitAt: '2026-12-29T19:10:00+09:00' }), SOLO), '같은 시각이면 표기가 달라도 받는다');
});

test('빠지거나 어긋난 값이 하나라도 있으면 비교 전체를 쓰지 않는다', () => {
  const wrong: [string, unknown][] = [
    ['없음', null], ['다른 호출', source({ callId: 'call_9' })], ['다른 순번', source({ version: 5 })], ['다른 마감', source({ waitLimitAt: '2026-12-29T10:15:00Z' })],
    ['마감 없음', source({ waitLimitAt: null })], ['목록 없음', source({ options: undefined })], ['빈 방식', source({ options: [null] })],
    ['지금 정보 없음', source({ current: null })], ['지금 방식이 다름', source({ current: now({ mode: 'SOLO' }) })], ['기준 없음', source({ current: now({ basisId: '' }) })],
    ['지금 경로 반쪽', source({ current: now({ routePlanId: 'rtp_1' }) })], ['같은 방식 둘', source({ options: [offer(), offer()] })],
    ...([
      { basisId: 'basis_2' }, { fareKrw: null }, { fareKrw: -1 }, { fareKrw: 1.5 }, { seconds: undefined }, { seconds: 0 }, { expiresAt: '곧' }, { expiresAt: null },
      { headcount: 2 }, { mode: 'PARTY_ONLY' }, { routePlanId: 'rtp_1', routeVersion: 2 },
    ].map((change) => [JSON.stringify(change), source({ options: [offer(change)] })]) as [string, unknown][]),
  ];
  for (const [name, found] of wrong) assert.equal(comparisonOf(found as ComparisonSource, SOLO), null, name);
  for (const change of [{ routePlanId: null, routeVersion: null }, { routePlanId: '../me' }, { routePlanId: 'rtp_2' }, { routeVersion: 3 }, { headcount: 1 }]) {
    assert.equal(comparisonOf(party(change), PARTY), null, JSON.stringify(change));
  }
});

test('보여 준 비교는 공급 쪽이 나중에 고쳐도 바뀌지 않는다', () => {
  const found = source() as { options: { fareKrw: number }[] } & ComparisonSource;
  const value = comparisonOf(found, SOLO)!;
  found.options[0].fareKrw = 1;
  assert.equal(value.options[0].fareKrw, 12000);
  assert.ok([value, value.current, value.options, value.options[0]].every(Object.isFrozen));
});

test('화면에는 지금과 바꿀 방식의 같은 항목과 두 기한을 보인다', () => {
  const rows = comparisonRows(comparisonOf(party(), PARTY)!, 42);
  const route = `일행 경로 ${routeCode('rtp_1')} · 버전 2`;
  assert.deepEqual(rows.current, [
    ['지금 방식', '동승으로 타기'], ['예상 총 요금', '9,000원'], ['예상 주행 시간', '20분 0초'], ['인원', '2명'], ['경로', route],
    ['호출 버전', '4'], ['이 금액의 기한', deadlineText('2026-12-29T10:02:00Z')],
  ]);
  assert.deepEqual(rows.options, [{ mode: 'PARTY_ONLY', items: [
    ['바꿀 방식', '일행끼리만 타기'], ['예상 총 요금', '12,000원'], ['예상 주행 시간', '15분 0초'], ['인원', '2명'], ['경로', route],
    ['호출 버전', '4'], ['이 금액의 기한', deadlineText('2026-12-29T10:01:00Z')],
  ] }]);
  assert.deepEqual(rows.limits, [['상대를 기다리는 마감', deadlineText(WAIT)], ['이 비교의 유효 시간', '42초']]);
  assert.equal(routeText(null), '일행 경로 없음');
});

test('초나 경로가 다르면 화면의 글자도 다르다', () => {
  assert.notEqual(durationText(1200), durationText(1201));
  assert.equal(durationText(59), '0분 59초');
  assert.notEqual(deadlineText('2026-12-29T10:01:00Z'), deadlineText('2026-12-29T10:01:01Z'));
  assert.equal(deadlineText('2026-12-29T10:01:00Z'), deadlineText('2026-12-29T19:01:00+09:00'));
  const plans = ['rtp_1', 'rtp_2', 'plan-A-000001', 'plan-B-000001', `rtp_${'a'.repeat(32)}`, `rtp_${'a'.repeat(31)}b`];
  assert.equal(new Set(plans.map((id) => routeText(id, 2))).size, plans.length);
  assert.notEqual(routeText('rtp_1', 2), routeText('rtp_1', 3));
  for (const id of plans) assert.match(routeCode(id), /^[0-9A-Z]{7}$/, '긴 ID를 그대로 보이지 않는다');
});

test('시간대가 있고 달력에 있는 시각만 읽는다', () => {
  const at = Date.UTC(2026, 11, 29, 10, 1);
  for (const [text, more] of [
    ['2026-12-29T10:01:00Z', 0], ['2026-12-29T10:01:00.5Z', 500], ['2026-12-29T10:01:00.123456Z', 123], ['2026-12-29T19:01:00+09:00', 0],
    ['2026-12-29T19:01:00.250+09:00', 250], ['2026-12-29T04:31:00-05:30', 0], ['2026-12-30T00:01:00+14:00', 0],
  ] as const) assert.equal(timeOf(text), at + more, text);
  assert.equal(timeOf('2028-02-29T00:00:00Z'), Date.UTC(2028, 1, 29));
  const wrong = [
    undefined, null, 0, '', '곧', '2026', '2026-12-29', '2026-12-29T10:01:00', '2026-12-29 10:01:00Z', '2026-12-29T10:01Z', '2026-02-29T10:01:00Z',
    '2026-02-30T10:01:00Z', '2026-13-01T10:01:00Z', '2026-00-10T10:01:00Z', '2026-12-00T10:01:00Z', '2026-12-29T24:00:00Z', '2026-12-29T10:60:00Z',
    '2026-12-29T10:01:60Z', '2026-12-29T10:01:00+24:00', '2026-12-29T10:01:00+0900', '2026-12-29T10:01:00.Z', ' 2026-12-29T10:01:00Z',
  ];
  for (const value of wrong) {
    assert.ok(Number.isNaN(timeOf(value)), String(value));
    assert.equal(isSameTime(value, value), false, '읽을 수 없는 시각끼리는 같다고 보지 않는다');
  }
});

test('시간대 없는 기한, 빈 기준, 0번 경로, 잘못된 ID는 비교 전체를 버린다', () => {
  for (const expiresAt of ['2026-12-29T10:01:00', '2026-02-30T10:01:00Z', '2026-12-29']) {
    assert.equal(comparisonOf(source({ options: [offer({ expiresAt })] }), SOLO), null, expiresAt);
    assert.equal(comparisonOf(source({ current: now({ expiresAt }) }), SOLO), null, expiresAt);
  }
  for (const waitLimitAt of ['2026-12-29T10:10:00', '곧']) {
    assert.equal(comparisonOf(source({ waitLimitAt }), { ...SOLO, waitLimitAt }), null, '양쪽이 똑같이 잘못돼도 받지 않는다');
  }
  for (const basisId of ['', ' ', '\t\n']) {
    assert.equal(comparisonOf(source({ current: now({ basisId }), options: [offer({ basisId })] }), SOLO), null, JSON.stringify(basisId));
  }
  for (const route of [{ routeVersion: 0 }, { routeVersion: -1 }, { routeVersion: 1.5 }, { routePlanId: ' ' }, { routePlanId: '' }, { routePlanId: 'a/b' }]) {
    const both = { ...ROUTE, ...route };
    const found = source({ current: now(both), options: [offer({ ...both, mode: 'PARTY_ONLY' })] });
    assert.equal(comparisonOf(found, PARTY), null, JSON.stringify(route));
  }
  for (const callId of ['', ' ', '../me']) assert.equal(comparisonOf(source({ callId }), { ...SOLO, callId }), null, JSON.stringify(callId));
  for (const version of [-1, 1.5, NaN]) assert.equal(comparisonOf(source({ version }), { ...SOLO, version }), null, String(version));
});

test('바꿀 방식이 없어도 지금 방식의 기한과 최초 마감 가운데 이른 쪽을 끝으로 남긴다', () => {
  const value = comparisonOf(source({ options: [], current: now({ expiresAt: '2026-12-29T10:30:00Z' }) }), SOLO);
  assert.deepEqual([value?.options.length, value?.endsAt], [0, WAIT]);
});
