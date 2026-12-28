import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createPoolApi, type Dispatch, type LimitChanges, type LimitName, type Limits, type Matching, type Proposal } from './api.ts';
import {
  canEditMatching, canRespond, changedFields, checkAnswer, chooseLimit, createLatest, createLive, createNotify, createOnce, createPendingKey, createVersions, dropoffText,
  failureOf, isAgreed, isAssigned, isDenied, isMatchingOver, isOngoing, isRefused, isSameProposal, isSupported, isUnsure, isWaitOpen, matchingChanges,
  matchingDeadline, matchingStatusOf, minutesText, phaseOf, proposalDeadline, readBoth, readConfirmed, readLatestMatching, routeId, savingText, secondsLeft, secondsSince,
  sessionKey, type Confirmed, type Live, type Seen,
} from './state.ts';

const NOW = Date.parse('2026-12-28T10:00:00Z');
const LATER = '2026-12-28T10:00:30Z';
const ENTRY = { callId: 'call_1', proposalId: 'prop_1' };
const failed = (status: number) => Object.assign(new Error('안내'), { status, code: 'X' });

const matching = (change: Partial<Matching> = {}): Matching => ({
  call_id: 'call_1', call_status: 'REQUESTED', matching_status: 'SEARCHING', elapsed_seconds: 300, wait_limit_at: '2026-12-28T10:10:00Z', remaining_seconds: 600,
  is_representative: true, state_version: 0, proposal: null,
  preferences: { taxi_type: 'MEDIUM', gender_rule: 'SAME_GENDER', max_size: 3, walk_limit_minutes: 8, wait_limit_minutes: 15, detour_limit_minutes: 10 },
  ...change,
});
const proposal = (change: Partial<Proposal> = {}): Proposal => ({
  proposal_id: 'prop_1', call_id: 'call_1', version: 1, status: 'REP_PENDING', expires_at: LATER, pickup_at: '2026-12-28T10:05:00Z', entrance: '동문',
  is_representative: true, is_response_required: true, decision: null, companion_count: 1, solo_fare_est: 15000, pooled_fare_est: 9000, fare_cap: 10000,
  detour_seconds: 0, wait_seconds: null, stops: [], close_reason: null, state_version: 4, ...change,
});
const dispatch = (change: Partial<Dispatch> = {}, summary: object = {}): Dispatch => ({
  call_id: 'call_1', call_status: 'REQUESTED', dispatch_status: 'WAITING_REPRESENTATIVES', trip: null, state_version: 4,
  proposal: { proposal_id: 'prop_1', status: 'REP_PENDING', expires_at: LATER, decision: null, close_reason: null, ...summary }, ...change,
});
const TRIP = {
  trip_id: 'trip_1', status: 'ASSIGNED', pickup_at: LATER, entrance: '동문', driver: { name: '김도현' },
  vehicle: { plate_number: '서울 32바 0001', model: null, color: null, taxi_type: 'MEDIUM' },
};
const phase = (p: Partial<Proposal>, d: Partial<Dispatch>, now = NOW) => {
  const mine = proposal(p);
  const { status, decision, expires_at, close_reason } = mine;
  const other = dispatch({ state_version: mine.state_version, ...d }, { status, decision, expires_at, close_reason });
  return phaseOf({ proposal: mine, dispatch: other, isMatched: isAgreed(ENTRY, mine, other) }, ENTRY, now);
};

test('경로는 /customer부터 시작하고 ID를 인코딩하며, 쓰기에만 키를 붙인다', async () => {
  const sent: unknown[][] = [];
  const pool = createPoolApi({ request: async (...args: unknown[]) => void sent.push(args) } as never);
  await pool.readPreferences();
  await pool.savePreferences({ walk_limit_minutes: 3 }, 'k1');
  await pool.readMatching('a/b?c');
  await pool.changeMatching('a/b', 0, { max_size: 2 }, 'k2');
  await pool.readProposal('p/1');
  await pool.readDispatch('a/b');
  await pool.respond('p/1', 2, 'DECLINED', 'k3');
  assert.deepEqual(sent, [
    ['GET', '/customer/me/pool-preferences'],
    ['PATCH', '/customer/me/pool-preferences', { body: { walk_limit_minutes: 3 }, idempotencyKey: 'k1' }],
    ['GET', '/customer/calls/a%2Fb%3Fc/matching'],
    ['PATCH', '/customer/calls/a%2Fb/preferences', { body: { version: 0, max_size: 2 }, idempotencyKey: 'k2' }],
    ['GET', '/customer/dispatch-proposals/p%2F1'],
    ['GET', '/customer/calls/a%2Fb/dispatch'],
    ['POST', '/customer/dispatch-proposals/p%2F1/responses', { body: { version: 2, decision: 'DECLINED' }, idempotencyKey: 'k3' }],
  ]);
});

test('키는 결과를 모르는 같은 요청을 다시 보낼 때만 다시 쓴다', () => {
  let n = 0;
  const keys = createPendingKey(() => `k${++n}`);
  assert.equal(keys.keyFor({ walk: 3 }), 'k1');
  assert.equal(keys.keyFor({ walk: 3 }), 'k1');
  assert.equal(keys.keyFor({ walk: 5 }), 'k2');
  assert.equal(keys.keyFor({ walk: 3 }), 'k3');
  keys.settle();
  assert.equal(keys.keyFor({ walk: 3 }), 'k4');
});

// useDraft와 useWrite가 하는 순서대로 편집값을 바꾸고 키에 알린다. 답이 오지 않은 저장만 흉내 내므로 settle은 부르지 않는다
function editorOf() {
  let n = 0;
  const keys = createPendingKey(() => `k${++n}`);
  let saved: Limits = matching().preferences;
  let draft: LimitChanges = {};
  const change = (next: LimitChanges) => {
    draft = next;
    keys.follow(draft);
  };
  return {
    pick: (name: LimitName, value: number) => change(chooseLimit(saved, draft, name, value)),
    read: (values: Partial<Limits> = {}) => {
      saved = { ...saved, ...values };
      change(changedFields(saved, draft));
    },
    send: () => keys.keyFor(changedFields(saved, draft)),
  };
}

test('답을 잃은 저장이 조회로 확인되면, 다른 기기가 바꾼 뒤 같은 값을 다시 골라도 새 키로 보낸다', () => {
  const one = editorOf();
  one.pick('walk_limit_minutes', 5);
  assert.equal(one.send(), 'k1');
  one.read({ walk_limit_minutes: 5 });
  one.read({ walk_limit_minutes: 3 });
  one.pick('walk_limit_minutes', 5);
  assert.equal(one.send(), 'k2');

  const many = editorOf();
  many.pick('walk_limit_minutes', 5);
  many.pick('max_size', 2);
  assert.equal(many.send(), 'k1');
  many.read({ walk_limit_minutes: 5, max_size: 2 });
  many.read({ walk_limit_minutes: 3, max_size: 3 });
  many.pick('max_size', 2);
  many.pick('walk_limit_minutes', 5);
  assert.equal(many.send(), 'k2');
});

test('편집값을 건드리지 않은 재시도는 같은 키로, 취소하거나 바꾼 뒤에는 새 키로 보낸다', () => {
  const untouched = editorOf();
  untouched.pick('walk_limit_minutes', 5);
  assert.deepEqual([untouched.send(), untouched.send()], ['k1', 'k1'], '조회에 실패하면 편집값이 그대로다');
  untouched.read();
  assert.equal(untouched.send(), 'k1', '아직 반영되지 않았다');
  untouched.read();
  untouched.pick('walk_limit_minutes', 5);
  assert.equal(untouched.send(), 'k1', '고른 값을 다시 눌러도 바뀐 것이 없다');

  const edits: [LimitName, number][][] = [
    [['walk_limit_minutes', 8], ['walk_limit_minutes', 5]],
    [['walk_limit_minutes', 7], ['walk_limit_minutes', 5]],
    [['max_size', 2], ['max_size', 3]],
  ];
  for (const picks of edits) {
    const edited = editorOf();
    edited.pick('walk_limit_minutes', 5);
    assert.equal(edited.send(), 'k1');
    for (const [name, value] of picks) edited.pick(name, value);
    assert.deepEqual([edited.send(), edited.send()], ['k2', 'k2'], JSON.stringify(picks));
  }
});

test('서버가 거절한 것과 결과를 모르는 것을 가린다', () => {
  for (const status of [400, 401, 403, 404, 409, 410]) assert.equal(isRefused(failed(status)), true, String(status));
  for (const status of [0, 200, 408, 429, 500, 503]) assert.equal(isRefused(failed(status)), false, String(status));
  assert.equal(isRefused(new TypeError('x')), false);
  for (const status of [401, 403, 404]) assert.equal(isDenied(failed(status)), true, String(status));
  for (const status of [0, 400, 408, 409, 429, 503]) assert.equal(isDenied(failed(status)), false, String(status));
  for (const status of [0, 401, 403, 404, 408, 409, 410, 429, 503]) assert.equal(isUnsure(failed(status)), true, String(status));
  for (const status of [400, 422]) assert.equal(isUnsure(failed(status)), false, String(status));
  assert.equal(isUnsure(new TypeError('x')), true);
  assert.deepEqual(failureOf(failed(403)), { message: '안내', isFinal: true });
  assert.deepEqual(failureOf(failed(0)), { message: '안내', isFinal: false });
  assert.deepEqual(failureOf(new TypeError('x')), { message: '잠시 후 다시 시도해 주세요.', isFinal: false });
});

test('토큰을 갱신해도 같은 세션이고, 다시 로그인하면 다른 세션이다', () => {
  const token = (sid: string, exp: number) => ['h', Buffer.from(JSON.stringify({ sub: '회원', sid, exp })).toString('base64url'), 's'].join('.');
  assert.equal(sessionKey(token('ses_1', 1)), sessionKey(token('ses_1', 2)));
  assert.notEqual(sessionKey(token('ses_1', 1)), sessionKey(token('ses_2', 1)));
  assert.equal(sessionKey('읽을 수 없는 토큰'), '읽을 수 없는 토큰');
});

test('늦게 온 앞선 조회는 버리고, 앞선 조회를 기다리던 쪽은 마지막 조회까지 기다린다', async () => {
  const inOrder = createLatest();
  const seen: string[] = [];
  const open: (() => void)[] = [];
  const read = (name: string) =>
    inOrder(async (isLatest) => {
      await new Promise<void>((done) => open.push(done));
      if (isLatest()) seen.push(name);
    });
  let isFirstDone = false;
  const first = read('앞').then(() => (isFirstDone = true));
  const second = read('뒤');
  open[0]();
  await new Promise((done) => setTimeout(done, 5));
  assert.deepEqual([seen, isFirstDone], [[], false]);
  open[1]();
  await Promise.all([first, second]);
  assert.deepEqual(seen, ['뒤']);
});

test('남은 시간은 null과 0을 가린다', () => {
  assert.equal(secondsLeft(null, 5), null);
  assert.equal(secondsLeft(0, 0), 0);
  assert.equal(secondsLeft(10, 3), 7);
  assert.equal(secondsLeft(10, 30), 0);
  assert.equal(secondsSince(1000, 3999), 2);
  assert.equal(secondsSince(5000, 1000), 0);
  assert.equal(minutesText(null), '계산 중');
  assert.equal(minutesText(0), '0초');
  assert.equal(minutesText(61), '약 2분');
});

test('조건은 대표가 상대를 찾는 중인 중형 동성 호출에서만 바꾼다', () => {
  assert.equal(canEditMatching(matching(), 'call_1', 0), true);
  const closed = { proposal_id: 'p', status: 'CLOSED', expires_at: LATER, decision: null, close_reason: 'REP_REJECTED' };
  assert.equal(canEditMatching(matching({ proposal: closed }), 'call_1', 0), true);
  const refused: Partial<Matching>[] = [
    { is_representative: false }, { call_status: 'PROVISIONAL' }, { matching_status: 'PROPOSED' }, { matching_status: 'WAIT_EXPIRED' }, { state_version: -1 },
    { proposal: { ...closed, status: 'REP_PENDING' } }, { proposal: { ...closed, status: 'HELD' } }, { remaining_seconds: 0 }, { remaining_seconds: null },
    { wait_limit_at: null }, { preferences: { ...matching().preferences, taxi_type: 'LARGE' } }, { preferences: { ...matching().preferences, gender_rule: 'ANY' } },
  ];
  for (const change of refused) assert.equal(canEditMatching(matching(change), 'call_1', 0), false, JSON.stringify(change));
  assert.equal(canEditMatching(matching(), 'call_2', 0), false);
  assert.equal(canEditMatching(matching(), 'call_1', 600), false);
});

test('바뀐 필드만 보내고, 이미 지난 대기 시간은 보내지 않는다', () => {
  const saved = matching().preferences;
  assert.deepEqual(changedFields(saved, { walk_limit_minutes: 8, max_size: 2 }), { max_size: 2 });
  assert.deepEqual(matchingChanges(matching(), 'call_1', { walk_limit_minutes: 3 }, 0), { walk_limit_minutes: 3 });
  assert.equal(matchingChanges(matching(), 'call_1', {}, 0), null);
  assert.equal(matchingChanges(matching(), 'call_1', { walk_limit_minutes: 8 }, 0), null);
  assert.deepEqual([isWaitOpen(5, 299), isWaitOpen(5, 300), isWaitOpen(5, 301)], [true, false, false]);
  assert.equal(matchingChanges(matching(), 'call_1', { wait_limit_minutes: 5 }, 0), null);
  assert.deepEqual(matchingChanges(matching(), 'call_1', { wait_limit_minutes: 10 }, 299), { wait_limit_minutes: 10 });
  assert.equal(matchingChanges(matching(), 'call_1', { wait_limit_minutes: 10 }, 300), null);
});

test('저장값으로 되돌린 편집값은 남지 않아 다른 기기의 저장값을 덮어쓰지 않는다', () => {
  const saved = matching().preferences;
  let draft = chooseLimit(saved, {}, 'walk_limit_minutes', 5);
  assert.deepEqual(draft, { walk_limit_minutes: 5 });
  draft = chooseLimit(saved, draft, 'walk_limit_minutes', 8);
  assert.deepEqual(draft, {});
  const elsewhere = { ...saved, walk_limit_minutes: 3 };
  draft = chooseLimit(elsewhere, changedFields(elsewhere, draft), 'max_size', 2);
  assert.deepEqual(matchingChanges(matching({ preferences: elsewhere }), 'call_1', draft, 0), { max_size: 2 });
});

test('새 저장값이 따라잡은 편집값은 버려 다음 조회에서 되살아나지 않는다', () => {
  const saved = matching().preferences;
  const caughtUp = changedFields({ ...saved, walk_limit_minutes: 5 }, { walk_limit_minutes: 5, max_size: 2 });
  assert.deepEqual(caughtUp, { max_size: 2 });
  assert.deepEqual(changedFields(saved, caughtUp), { max_size: 2 });
});

test('중형 동성 조건만 고칠 수 있다', () => {
  assert.equal(isSupported({ taxi_type: 'MEDIUM', gender_rule: 'SAME_GENDER' }), true);
  assert.equal(isSupported({ taxi_type: 'LARGE', gender_rule: 'SAME_GENDER' }), false);
  assert.equal(isSupported({ taxi_type: 'MEDIUM', gender_rule: 'ANY' }), false);
});

test('매칭 화면은 진행 중인 제안의 마감을, 없으면 대기 한도를 기다린다', () => {
  const at = (change: Partial<Matching>) => matchingDeadline({ value: matching(change), at: NOW - 5000, receivedAt: NOW })?.at ?? null;
  const summary = (status: string) => ({ proposal_id: 'prop_1', status, expires_at: LATER, decision: null, close_reason: null });
  assert.equal(at({ matching_status: 'SEARCHING', proposal: summary('HELD') }), Date.parse(LATER) + 1000);
  assert.equal(at({ matching_status: 'PROPOSED', proposal: summary('REP_PENDING') }), Date.parse(LATER) + 1000);
  assert.equal(at({ matching_status: 'DISPATCHING', proposal: summary('DRIVER_PENDING') }), Date.parse(LATER) + 1000);
  assert.equal(at({}), NOW + 601_000, '조회를 시작한 때가 아니라 답을 받은 때부터 센다');
  assert.equal(at({ proposal: summary('CLOSED') }), NOW + 601_000);
  assert.equal(at({ remaining_seconds: 0 }), NOW + 1000);
  assert.equal(at({ remaining_seconds: null }), null);
  assert.equal(at({ wait_limit_at: null, remaining_seconds: null }), null);
  for (const matching_status of ['WAIT_EXPIRED', 'MATCHED', 'ENDED']) assert.equal(at({ matching_status }), null, matching_status);
});

test('호출이 끝났으면 MATCHED여도 끝난 것으로 보고, 임시 확보는 확정과 가린다', () => {
  const held = { proposal_id: 'prop_1', status: 'DRIVER_PENDING', expires_at: LATER, decision: null, close_reason: null };
  const cases: [string, string, string, boolean][] = [
    ['COMPLETED', 'MATCHED', 'COMPLETED', true], ['COMPLETED', 'ENDED', 'COMPLETED', true], ['COMPLETED', 'SEARCHING', 'COMPLETED', true],
    ['CANCELED', 'MATCHED', 'ENDED', true], ['CANCELED', 'WAIT_EXPIRED', 'ENDED', true], ['NO_SHOW', 'MATCHED', 'ENDED', true],
    ['UNMATCHED', 'ENDED', 'ENDED', true], ['UNMATCHED', 'WAIT_EXPIRED', 'WAIT_EXPIRED', true], ['REQUESTED', 'WAIT_EXPIRED', 'WAIT_EXPIRED', true],
    ['PROVISIONAL', 'MATCHED', 'PROVISIONAL', false], ['PROVISIONAL', 'DISPATCHING', 'DISPATCHING', false],
    ['CONFIRMED', 'MATCHED', 'MATCHED', false], ['BOARDED', 'MATCHED', 'MATCHED', false], ['REQUESTED', 'SEARCHING', 'SEARCHING', false],
  ];
  for (const [call_status, matching_status, status, isOver] of cases) {
    const m = matching({ call_status, matching_status });
    const name = `${call_status} ${matching_status}`;
    assert.deepEqual([matchingStatusOf(m), isMatchingOver(m)], [status, isOver], name);
    if (!isOver) continue;
    assert.equal(canEditMatching(m, 'call_1', 0), false, name);
    for (const proposal of [null, held]) assert.equal(matchingDeadline({ value: { ...m, proposal }, at: NOW, receivedAt: NOW }), null, name);
  }
});

test('임시 확보여도 기사 응답을 기다리면 기사를 찾는 중으로 보고 그 마감을 기다린다', () => {
  const of = (call_status: string, matching_status: string, status: string) =>
    matching({ call_status, matching_status, proposal: { proposal_id: 'prop_1', status, expires_at: LATER, decision: 'ACCEPTED', close_reason: null } });
  const searching = of('PROVISIONAL', 'MATCHED', 'DRIVER_PENDING');
  assert.deepEqual([matchingStatusOf(searching), isMatchingOver(searching), canEditMatching(searching, 'call_1', 0)], ['DISPATCHING', false, false]);
  assert.equal(matchingDeadline({ value: searching, at: NOW, receivedAt: NOW })?.at, Date.parse(LATER) + 1000);
  assert.equal(matchingStatusOf(of('REQUESTED', 'DISPATCHING', 'DRIVER_PENDING')), 'DISPATCHING');
  assert.equal(matchingStatusOf(of('PROVISIONAL', 'MATCHED', 'CONFIRMED')), 'PROVISIONAL');
  assert.equal(matchingStatusOf(of('CONFIRMED', 'MATCHED', 'DRIVER_PENDING')), 'MATCHED');
  assert.equal(matchingStatusOf(of('COMPLETED', 'MATCHED', 'DRIVER_PENDING')), 'COMPLETED');
});

test('제안 화면은 맞는 응답의 대표 응답과 기사 찾기 마감만 기다린다', () => {
  const at = (status: string, isMatched = true) => proposalDeadline({ proposal: proposal({ status }), dispatch: dispatch(), isMatched })?.at ?? null;
  assert.deepEqual([at('REP_PENDING'), at('DRIVER_PENDING')], [Date.parse(LATER) + 1000, Date.parse(LATER) + 1000]);
  assert.deepEqual([at('REP_PENDING', false), at('CLOSED'), at('CONFIRMED')], [null, null, null]);
});

test('마감 뒤 조회는 표시된 초가 다 지난 때에 단계와 마감마다 한 번만 한다', () => {
  const isDue = createOnce();
  const of = (status: string, expires_at = LATER) => proposalDeadline({ proposal: proposal({ status, expires_at }), dispatch: dispatch(), isMatched: true });
  const end = Date.parse(LATER);
  assert.deepEqual([0, 999, 1000, 1001, 60_000].map((late) => isDue(of('REP_PENDING'), end + late)), [false, false, true, false, false]);
  assert.deepEqual([999, 1000, 2000].map((late) => isDue(of('DRIVER_PENDING'), end + late)), [false, true, false], '시각이 같아도 단계가 다르면 따로 본다');
  assert.equal(isDue(of('REP_PENDING'), end + 3000), false, '앞 단계로 돌아가도 되풀이하지 않는다');
  assert.equal(isDue(of('DRIVER_PENDING', '2026-12-28T10:01:00Z'), end + 31_000), true);
  assert.deepEqual([isDue(null, end), isDue(of('REP_PENDING', 'x'), end)], [false, false]);

  const isWaitDue = createOnce();
  const wait = (remaining_seconds: number, receivedAt: number) => matchingDeadline({ value: matching({ remaining_seconds }), at: receivedAt, receivedAt });
  assert.deepEqual([999, 1000].map((late) => isWaitDue(wait(0, NOW), NOW + late)), [false, true]);
  assert.equal(isWaitDue(wait(0, NOW + 1000), NOW + 9000), false, '서버가 아직 찾는 중이라고 답해도 되풀이하지 않는다');
});

test('마감은 로그인과 호출마다 따로 한 번씩 알리고, 두 화면이 같은 단계를 보면 한 번만 알린다', () => {
  const isDue = createOnce();
  const end = Date.parse(LATER) + 1000;
  const mine = proposalDeadline({ proposal: proposal(), dispatch: dispatch(), isMatched: true });
  const summary = { proposal_id: 'prop_1', status: 'REP_PENDING', expires_at: LATER, decision: null, close_reason: null };
  const same = matchingDeadline({ value: matching({ matching_status: 'PROPOSED', proposal: summary }), at: NOW, receivedAt: NOW });
  assert.equal(isDue(mine, end - 1, 'ses_1', 'call_1'), false);
  assert.deepEqual([isDue(mine, end, 'ses_1', 'call_1'), isDue(mine, end, 'ses_1', 'call_1'), isDue(same, end, 'ses_1', 'call_1')], [true, false, false]);
  assert.deepEqual([isDue(mine, end, 'ses_2', 'call_1'), isDue(mine, end, 'ses_1', 'call_2')], [true, true]);
});

test('떠난 화면이면 알리지 않고, 받는 쪽이 실패해도 알린 쪽은 실패하지 않는다', async () => {
  const screen = { isActive: true };
  let count = 0;
  const notifyWith = (onChange: () => unknown) =>
    createNotify(() => screen.isActive, () => {
      count++;
      return onChange();
    });
  const broken = () => {
    throw new Error('x');
  };
  for (const onChange of [() => {}, broken, async () => broken()]) assert.doesNotThrow(notifyWith(onChange));
  assert.equal(count, 3);
  screen.isActive = false;
  notifyWith(() => {})();
  assert.equal(count, 3);
  await new Promise((done) => setTimeout(done, 5)); // 잡지 못한 거절이 있으면 여기서 테스트가 실패한다
});

test('조회가 시작되면 화면이 다시 그려지기 전부터 끝날 때까지 조회 중으로 본다', async () => {
  const { calls, load, isLoading } = liveOf(true);
  assert.equal(isLoading(), false);
  const first = load();
  assert.equal(isLoading(), true);
  const second = load();
  calls[0].done('앞');
  await new Promise((done) => setTimeout(done, 5));
  assert.equal(isLoading(), true, '밀려난 조회가 끝나도 마지막 조회를 기다린다');
  calls[1].fail(failed(503));
  await Promise.all([first, second]);
  assert.equal(isLoading(), false);
});

test('두 조회의 ID, 번호, 상태, 결정, 만료가 모두 같아야 한다', () => {
  assert.equal(isSameProposal(ENTRY, proposal(), dispatch()), true);
  const wrong: [Proposal, Dispatch][] = [
    [proposal({ call_id: 'call_2' }), dispatch()], [proposal({ proposal_id: 'prop_2' }), dispatch()], [proposal(), dispatch({ call_id: 'call_2' })],
    [proposal(), dispatch({}, { proposal_id: 'prop_2' })], [proposal(), dispatch({ proposal: null })], [proposal(), dispatch({ state_version: 5 })],
    [proposal(), dispatch({}, { status: 'DRIVER_PENDING' })], [proposal(), dispatch({}, { decision: 'ACCEPTED' })],
    [proposal(), dispatch({}, { expires_at: '2026-12-28T10:00:31Z' })],
  ];
  for (const [p, d] of wrong) {
    assert.equal(isSameProposal(ENTRY, p, d), false);
    assert.equal(canRespond(ENTRY, p, d, NOW), false);
  }
  assert.equal(isSameProposal({ callId: 'call_2', proposalId: 'prop_2' }, proposal({ call_id: 'call_2', proposal_id: 'prop_2' }), dispatch()), false);
});

test('주소의 ID는 글자, 숫자, _, -로 된 하나의 값만 받는다', () => {
  for (const id of ['call_1', 'prop-2', '0b9f6a52-1c3d-4e5f-8a7b-9c0d1e2f3a4b']) assert.equal(routeId(id), id);
  for (const id of [undefined, null, '', ' ', 'call 1', 'call_1\n', '.', '..', 'a.b', 'a/b', 'a\\b', 'a%2Fb', 'a?b', 'a#b', '호출', 1, ['call_1'], []]) {
    assert.equal(routeId(id), null, JSON.stringify(id));
  }
});

test('같은 로그인과 호출에서 본 적 있는 번호보다 낮으면 받지 않는다', () => {
  const versions = createVersions();
  const at = (state_version: unknown, call_id = 'call_1') => ({ call_id, state_version: state_version as number });
  const accept = versions('ses_1', 'call_1');
  assert.deepEqual([accept(at(0)), accept(at(5)), accept(at(4))], [true, true, false]);
  assert.equal(versions('ses_1', 'call_1')(at(4)), false, '다른 화면도 같은 기억을 쓴다');
  assert.deepEqual([accept(at(9, 'call_2')), accept(at(5))], [false, true], '다른 호출의 번호는 기억하지 않는다');
  assert.deepEqual([versions('ses_2', 'call_1')(at(4)), versions('ses_1', 'call_2')(at(4, 'call_2'))], [true, true]);
  for (const wrong of [-1, 5.5, NaN, Infinity, '6', null, undefined]) assert.equal(accept(at(wrong)), false, String(wrong));
  assert.deepEqual([accept(at(5), at(6)), accept(at(5), at(5)), accept(at(6), at(6))], [false, false, true]);
});

test('제안은 어긋나면 바로 버리고 한 번만 다시 읽으며, 앞서 본 번호로 돌아가지 않는다', async () => {
  const run = async (answers: [number, number][], isCurrent = () => true) => {
    let [reads, discards] = [0, 0];
    const read = async (): Promise<[Proposal, Dispatch]> => {
      const [mine, other] = answers[reads++];
      return [proposal({ state_version: mine }), dispatch({ state_version: other })];
    };
    const seen = await readConfirmed(read, ENTRY, createVersions()('ses_1', 'call_1'), { isCurrent, discard: () => void discards++ });
    return [reads, discards, seen.isMatched];
  };
  assert.deepEqual(await run([[4, 4]]), [1, 0, true]);
  assert.deepEqual(await run([[4, 5], [5, 5]]), [2, 1, true]);
  assert.deepEqual(await run([[4, 5], [4, 4]]), [2, 2, false]);
  assert.deepEqual(await run([[5, 4], [4, 4]]), [2, 2, false]);
  assert.deepEqual(await run([[4, 5], [5, 6], [6, 6]]), [2, 2, false]);
  assert.deepEqual(await run([[-1, -1], [-1, -1]]), [2, 2, false]);
  assert.deepEqual(await run([[4, 5], [5, 5]], () => false), [1, 1, false], '화면이나 로그인이 바뀌면 다시 읽지 않는다');
  assert.equal(phaseOf({ proposal: proposal(), dispatch: dispatch(), isMatched: false }, ENTRY, NOW), 'mismatch');
});

test('두 조회가 같아도 상태 조합이 모순이면 버리고 한 번만 다시 읽는다', async () => {
  const run = async (calls: string[]) => {
    let [reads, discards] = [0, 0];
    const read = async (): Promise<[Proposal, Dispatch]> => [proposal(), dispatch({ call_status: calls[reads++] })];
    const seen = await readConfirmed(read, ENTRY, createVersions()('ses_1', 'call_1'), { isCurrent: () => true, discard: () => void discards++ });
    return [reads, discards, phaseOf(seen, ENTRY, NOW)];
  };
  assert.deepEqual(await run(['REQUESTED']), [1, 0, 'respond']);
  assert.deepEqual(await run(['PROVISIONAL']), [1, 0, 'respond']);
  assert.deepEqual(await run(['CONFIRMED', 'PROVISIONAL']), [2, 1, 'respond']);
  assert.deepEqual(await run(['CONFIRMED', 'CONFIRMED', 'PROVISIONAL']), [2, 2, 'mismatch']);
});

test('매칭 상태도 낮은 번호나 다른 호출이면 한 번만 다시 읽는다', async () => {
  const run = async (answers: Partial<Matching>[], isCurrent = () => true) => {
    let reads = 0;
    const accept = createVersions()('ses_1', 'call_1');
    accept({ call_id: 'call_1', state_version: 5 });
    const read = async () => matching(answers[reads++]);
    const seen = await readLatestMatching(read, accept, { isCurrent, discard: () => {} }).then((m) => m.state_version, () => null);
    return [reads, seen];
  };
  assert.deepEqual(await run([{ state_version: 5 }]), [1, 5]);
  assert.deepEqual(await run([{ state_version: 4 }, { state_version: 6 }]), [2, 6]);
  assert.deepEqual(await run([{ state_version: 4 }, { state_version: 4 }, { state_version: 6 }]), [2, null]);
  assert.deepEqual(await run([{ call_id: 'call_2', state_version: 9 }, { state_version: 5 }]), [2, 5]);
  assert.deepEqual(await run([{ state_version: 4 }, { state_version: 6 }], () => false), [1, null]);
});

function liveOf(isDroppedOnFailure: boolean) {
  const view: Live<string> = { seen: null, failure: null, busy: false };
  const screen = { isActive: true };
  const calls: { done: (value: string) => void; fail: (e: unknown) => void }[] = [];
  const live = createLive<string>(() => screen.isActive, (change) => void Object.assign(view, change), isDroppedOnFailure);
  const load = () => live.load(() => new Promise<string>((done, fail) => void calls.push({ done, fail })));
  const now = () => [view.seen?.value ?? null, view.busy, live.current()?.value ?? null];
  return { view, screen, calls, load, now, drop: live.drop, isLoading: live.isLoading };
}

test('쓰기 권한이 거절되면 앞의 자료를 바로 버리고, 다시 조회에 성공해야 새 자료를 쓴다', async () => {
  for (const isDropped of [true, false]) {
    const { view, calls, load, now, drop } = liveOf(isDropped);
    const first = load();
    calls[0].done('앞');
    await first;
    const old = load();
    drop();
    assert.deepEqual(now(), [null, true, null]);
    const second = load();
    calls[1].done('거절되기 전에 시작한 조회');
    await new Promise((done) => setTimeout(done, 5));
    assert.deepEqual(now(), [null, true, null]);
    calls[2].fail(failed(503));
    await Promise.all([old, second]);
    assert.deepEqual([now(), view.failure], [[null, false, null], { message: '안내', isFinal: false }]);
    const third = load();
    calls[3].done('새 권한');
    await third;
    assert.deepEqual(now(), ['새 권한', false, '새 권한']);
  }
});

test('떠난 화면이어도 권한이 거절되면 앞의 자료를 버린다', async () => {
  const { screen, calls, load, now, drop } = liveOf(false);
  const first = load();
  calls[0].done('앞');
  await first;
  screen.isActive = false;
  drop();
  screen.isActive = true;
  assert.deepEqual(now(), [null, false, null]);
});

test('조회 중에는 앞의 자료를 보여 주기만 하고 쓰기에는 주지 않는다', async () => {
  const { calls, load, now } = liveOf(true);
  const first = load();
  assert.deepEqual(now(), [null, true, null]);
  calls[0].done('앞');
  await first;
  assert.deepEqual(now(), ['앞', false, '앞']);
  const second = load();
  assert.deepEqual(now(), ['앞', true, null]);
  calls[1].done('뒤');
  await second;
  assert.deepEqual(now(), ['뒤', false, '뒤']);
});

test('제안 조회에 실패하면 앞의 제안을 버리고, 다른 화면은 거절일 때만 버린다', async () => {
  for (const isDropped of [true, false]) {
    for (const status of [0, 403, 409, 410, 503]) {
      const { view, calls, load, now } = liveOf(isDropped);
      const first = load();
      calls[0].done('앞');
      await first;
      const second = load();
      calls[1].fail(failed(status));
      await second;
      assert.deepEqual(now(), [isDropped || isRefused(failed(status)) ? null : '앞', false, null], `${isDropped} ${status}`);
      assert.deepEqual(view.failure?.message, '안내');
    }
  }
});

test('화면을 떠나거나 로그인이 바뀌면 진행 중이던 조회를 버리고 새로 조회하지 않는다', async () => {
  const { screen, calls, load, now } = liveOf(true);
  const first = load();
  screen.isActive = false;
  calls[0].done('앞');
  await first;
  assert.deepEqual(now(), [null, true, null]);
  await load();
  assert.equal(calls.length, 1);
  screen.isActive = true;
  const second = load();
  calls[1].done('뒤');
  await second;
  assert.deepEqual(now(), ['뒤', false, '뒤']);
  screen.isActive = false;
  assert.deepEqual(now(), ['뒤', false, null]);
});

test('임시 확보한 두 호출의 대표는 한 번의 조회로 답할 수 있다', async () => {
  for (const callId of ['call_1', 'call_2']) {
    const entry = { callId, proposalId: 'prop_1' };
    let [reads, discards] = [0, 0];
    const read = async (): Promise<[Proposal, Dispatch]> => {
      reads++;
      return [proposal({ call_id: callId, version: 1, state_version: 1 }), dispatch({ call_id: callId, call_status: 'PROVISIONAL', state_version: 1 })];
    };
    const seen = await readConfirmed(read, entry, createVersions()('ses_1', callId), { isCurrent: () => true, discard: () => void discards++ });
    assert.deepEqual([reads, discards, seen.isMatched, phaseOf(seen, entry, NOW)], [1, 0, true, 'respond'], callId);
  }
});

test('임시 확보여도 서버가 답을 요청한 대표만 답하고, 배정으로 보이지 않는다', () => {
  const provisional = { call_status: 'PROVISIONAL' };
  assert.equal(canRespond(ENTRY, proposal(), dispatch(provisional), NOW), true);
  assert.equal(canRespond(ENTRY, proposal({ state_version: 0 }), dispatch({ ...provisional, state_version: 0 }), NOW), true, '순번은 0부터다');
  assert.equal(phase({}, provisional, Date.parse(LATER)), 'overdue');
  assert.equal(phase({ is_response_required: false }, provisional), 'checking', '점유를 잃으면 서버가 답을 요청하지 않는다');
  assert.equal(phase({ is_representative: false, is_response_required: false }, provisional), 'member');
  assert.equal(phase({ is_representative: false }, provisional), 'member');
  assert.equal(phase({ decision: 'ACCEPTED', is_response_required: false }, provisional), 'waiting');
  assert.equal(phase({ status: 'DRIVER_PENDING', decision: 'ACCEPTED' }, { ...provisional, dispatch_status: 'WAITING_DRIVER' }), 'searching');
  assert.equal(phase({ status: 'HELD' }, { ...provisional, dispatch_status: 'SEARCHING' }), 'checking');
  for (const call_status of ['CONFIRMED', 'BOARDED', 'CANCELED', 'UNMATCHED', 'NO_SHOW', 'COMPLETED', 'NEW_STATUS']) {
    assert.equal(canRespond(ENTRY, proposal(), dispatch({ call_status }), NOW), false, call_status);
    assert.equal(phase({}, { call_status }), 'mismatch', call_status);
  }
});

test('답하기 직전에 보여 준 자료인지와 같은 로그인과 호출에서 본 최신 번호인지 다시 확인한다', () => {
  const versions = createVersions();
  const seenOf = (p: Partial<Proposal> = {}, isMatched = true): Seen<Confirmed> => {
    const mine = proposal(p);
    return { value: { proposal: mine, dispatch: dispatch({ call_status: 'PROVISIONAL', state_version: mine.state_version }), isMatched }, at: NOW, receivedAt: NOW };
  };
  const check = (shown: Seen<Confirmed> | null, fresh = shown, now = NOW) => checkAnswer(ENTRY, shown, fresh, versions('ses_1', 'call_1'), now);
  const shown = seenOf();
  assert.equal(check(shown), 'send');
  assert.deepEqual([check(null), check(shown, null), check(null, shown), check(shown, seenOf())], [null, null, null, null], '보여 준 자료가 아니면 보내지 않는다');
  assert.equal(check(shown, shown, Date.parse(LATER)), null);
  for (const one of [seenOf({}, false), seenOf({ is_response_required: false }), seenOf({ is_representative: false }), seenOf({ call_id: 'call_2' }), seenOf({ proposal_id: 'prop_2' })]) {
    assert.equal(check(one), null);
  }

  versions('ses_2', 'call_1')({ call_id: 'call_1', state_version: 9 });
  versions('ses_1', 'call_2')({ call_id: 'call_2', state_version: 9 });
  assert.equal(check(shown), 'send', '다른 로그인이나 다른 호출의 번호는 막지 않는다');
  versions('ses_1', 'call_1')({ call_id: 'call_1', state_version: 5 });
  assert.deepEqual([check(shown), check(shown)], ['reload', 'reload']);
  assert.equal(check(seenOf({ state_version: 5 })), 'send');
});

test('다시 조회하는 중이거나 조회한 뒤에는 앞서 보여 준 버튼으로 답을 보내지 않는다', async () => {
  const view: Live<Confirmed> = { seen: null, failure: null, busy: false };
  const live = createLive<Confirmed>(() => true, (change) => void Object.assign(view, change), true);
  const accept = createVersions()('ses_1', 'call_1');
  const load = (state_version: number) =>
    live.load((turn) => readConfirmed(async () => [proposal({ state_version }), dispatch({ call_status: 'PROVISIONAL', state_version })], ENTRY, accept, turn));
  const check = (shown: Seen<Confirmed> | null) => checkAnswer(ENTRY, shown, live.current(), accept, NOW);
  await load(4);
  const old = view.seen;
  assert.equal(check(old), 'send');
  const again = load(5);
  assert.equal(check(old), null);
  await again;
  assert.deepEqual([check(old), check(view.seen)], [null, 'send']);
});

const tick = () => new Promise((done) => setTimeout(done, 5));

// 제안 화면처럼 두 GET을 함께 조회하되, 각 GET의 답을 시험에서 따로 준다
function proposalScreenOf(versions = createVersions(), session = 'ses_1', callId = 'call_1') {
  const entry = { callId, proposalId: 'prop_1' };
  const accept = versions(session, callId);
  const view: Live<Confirmed> = { seen: null, failure: null, busy: false };
  const live = createLive<Confirmed>(() => true, (change) => void Object.assign(view, change), true);
  type Answer = { done: (state_version: number) => void; fail: (e: unknown) => void };
  const gets: Record<'proposal' | 'dispatch', Answer[]> = { proposal: [], dispatch: [] };
  const get = <T>(name: 'proposal' | 'dispatch', valueOf: (state_version: number) => T) =>
    new Promise<T>((done, fail) => void gets[name].push({ done: (state_version) => done(valueOf(state_version)), fail }));
  const readProposal = () => get('proposal', (state_version) => proposal({ call_id: callId, state_version }));
  const readDispatch = () => get('dispatch', (state_version) => dispatch({ call_id: callId, call_status: 'PROVISIONAL', state_version }));
  const load = () => live.load((turn) => readConfirmed(() => readBoth(accept, readProposal(), readDispatch()), entry, accept, turn));
  const answerBoth = (turn: number, state_version: number) => {
    gets.proposal[turn].done(state_version);
    gets.dispatch[turn].done(state_version);
  };
  const check = () => checkAnswer(entry, view.seen, live.current(), accept, NOW);
  const shown = () => view.seen?.value.proposal.state_version ?? null;
  return { view, gets, accept, load, answerBoth, check, shown, isLoading: live.isLoading };
}

const PAIRS = [['proposal', 'dispatch'], ['dispatch', 'proposal']] as const;

test('겹친 앞선 조회의 한쪽만 더 높은 번호로 답해도, 짝이 늦거나 실패한 것과 상관없이 낡은 제안에는 답하지 않는다', async () => {
  for (const [higher, pair] of PAIRS) {
    for (const pairIs of ['늦음', '나중에 실패', '먼저 실패']) {
      const name = `${higher} ${pairIs}`;
      const { view, gets, load, answerBoth, check, shown, isLoading } = proposalScreenOf();
      const old = load();
      const latest = load();
      answerBoth(1, 1);
      await latest;
      if (pairIs === '먼저 실패') gets[pair][0].fail(failed(503));
      await tick();
      assert.equal(check(), 'send', name);

      gets[higher][0].done(2);
      await tick();
      assert.equal(check(), 'reload', name);
      if (pairIs === '나중에 실패') gets[pair][0].fail(failed(503));
      await tick();
      assert.deepEqual([check(), shown(), view.failure], ['reload', 1, null], name);

      // 제안 화면의 answer와 refresh가 하는 순서
      let posts = 0;
      const notices: unknown[][] = [];
      const notify = createNotify(() => true, (...args: unknown[]) => notices.push(args));
      const answer = async () => {
        const result = check();
        if (result === 'send') posts++;
        if (result !== 'reload' || isLoading()) return;
        notify();
        await load();
      };
      const answers = [answer(), answer()];
      answerBoth(2, 2);
      await Promise.all(answers);
      assert.deepEqual([posts, notices, shown(), check()], [0, [[]], 2, 'send'], name);

      gets[pair][0].done(1);
      await old;
      assert.deepEqual([shown(), check(), gets.proposal.length, gets.dispatch.length], [2, 'send', 3, 3], `${name}: 밀려난 조회는 화면을 바꾸거나 다시 읽지 않는다`);
    }
  }
});

test('앞선 조회의 한쪽이 먼저 더 높은 번호로 답하면, 뒤이은 낮은 번호는 보여 주지 않고 한 번만 다시 읽는다', async () => {
  for (const [higher, pair] of PAIRS) {
    const { gets, load, answerBoth, check, shown } = proposalScreenOf();
    const old = load();
    const latest = load();
    gets[higher][0].done(2);
    gets[pair][0].fail(failed(503));
    await tick();
    answerBoth(1, 1);
    await tick();
    assert.deepEqual([shown(), check(), gets.proposal.length, gets.dispatch.length], [null, null, 3, 3], higher);
    answerBoth(2, 2);
    await Promise.all([old, latest]);
    assert.deepEqual([shown(), check(), gets.proposal.length], [2, 'send', 3], higher);
  }
});

test('한쪽만 답한 번호도 조회를 시작한 로그인과 호출에만 남고, 다른 호출의 답이나 잘못된 번호는 남지 않는다', async () => {
  for (const [higher] of PAIRS) {
    const versions = createVersions();
    const mine = proposalScreenOf(versions);
    const others = [proposalScreenOf(versions, 'ses_2'), proposalScreenOf(versions, 'ses_1', 'call_2')];
    const old = mine.load();
    for (const screen of [mine, ...others]) {
      const latest = screen.load();
      screen.answerBoth(screen === mine ? 1 : 0, 1);
      await latest;
    }
    for (const wrong of [{ call_id: 'call_2', state_version: 9 }, { state_version: -1 }, { state_version: 2.5 }]) {
      await assert.rejects(readBoth(mine.accept, Promise.resolve(proposal(wrong)), Promise.reject(failed(503))));
      await assert.rejects(readBoth(mine.accept, Promise.reject(failed(503)), Promise.resolve(dispatch(wrong))));
    }
    await tick();
    assert.deepEqual([mine, ...others].map((screen) => screen.check()), ['send', 'send', 'send'], higher);
    mine.gets[higher][0].done(2);
    await tick();
    assert.deepEqual([mine, ...others].map((screen) => screen.check()), ['reload', 'send', 'send'], higher);
    mine.answerBoth(0, 2);
    await old;
  }
});

test('함께 나올 수 없는 상태 조합은 모두 맞지 않는 것으로 본다', () => {
  const accepted = { decision: 'ACCEPTED' as const };
  const wrong: [Partial<Proposal>, Partial<Dispatch>][] = [
    [{ status: 'HELD' }, {}], [{ status: 'HELD' }, { call_status: 'CONFIRMED', dispatch_status: 'SEARCHING' }],
    [{}, { dispatch_status: 'SEARCHING' }], [{}, { dispatch_status: 'WAITING_DRIVER' }], [{}, { call_status: 'CANCELED', dispatch_status: 'ENDED' }],
    [{ decision: 'DECLINED' }, {}],
    [{ status: 'DRIVER_PENDING', ...accepted }, {}], [{ status: 'DRIVER_PENDING' }, { dispatch_status: 'WAITING_DRIVER' }],
    [{ status: 'DRIVER_PENDING', ...accepted }, { call_status: 'CONFIRMED', dispatch_status: 'WAITING_DRIVER' }],
    [{ status: 'CLOSED' }, {}], [{ status: 'CLOSED' }, { call_status: 'CONFIRMED', dispatch_status: 'ASSIGNED', trip: TRIP }],
    [{ status: 'CONFIRMED', ...accepted }, { dispatch_status: 'SEARCHING' }], [{ status: 'CONFIRMED', ...accepted }, { dispatch_status: 'ENDED' }],
    [{ status: 'CONFIRMED', ...accepted }, { call_status: 'CANCELED', dispatch_status: 'CONFIRMING' }],
    [{ status: 'NEW_STATUS' }, {}], [{}, { dispatch_status: 'NEW_STATUS' }],
  ];
  for (const [p, d] of wrong) assert.equal(phase(p, d), 'mismatch', JSON.stringify([p, d]));
});

test('답은 대표가 만료 전에 한 번만 보낸다', () => {
  assert.equal(canRespond(ENTRY, proposal(), dispatch(), NOW), true);
  const refused: unknown[] = [
    { is_representative: false }, { is_response_required: false }, { is_representative: undefined }, { is_response_required: undefined }, { is_representative: 'true' },
    { is_response_required: 1 }, { decision: undefined }, { version: 0 }, { version: -1 }, { version: 1.5 }, { version: '1' }, { version: undefined },
  ];
  for (const change of refused) assert.equal(canRespond(ENTRY, proposal(change as Partial<Proposal>), dispatch(), NOW), false, JSON.stringify(change));
  for (const state_version of [-1, 1.5, NaN]) assert.equal(canRespond(ENTRY, proposal({ state_version }), dispatch({ state_version }), NOW), false, String(state_version));
  assert.equal(canRespond(ENTRY, proposal({ decision: 'ACCEPTED' }), dispatch({}, { decision: 'ACCEPTED' }), NOW), false);
  assert.equal(canRespond(ENTRY, proposal({ status: 'DRIVER_PENDING' }), dispatch({}, { status: 'DRIVER_PENDING' }), NOW), false);
  assert.equal(canRespond(ENTRY, proposal(), dispatch({ dispatch_status: 'WAITING_DRIVER' }), NOW), false);
  assert.equal(canRespond(ENTRY, proposal(), dispatch({ call_status: 'CANCELED' }), NOW), false);
  assert.deepEqual([-1, 0].map((late) => canRespond(ENTRY, proposal(), dispatch(), Date.parse(LATER) + late)), [true, false]);
  assert.equal(canRespond(ENTRY, proposal({ expires_at: 'x' }), dispatch({}, { expires_at: 'x' }), NOW), false);
});

test('제안의 단계', () => {
  assert.equal(phase({}, {}), 'respond');
  assert.equal(phase({}, {}, Date.parse(LATER)), 'overdue', '만료됐는지는 서버가 정한다');
  assert.equal(phase({ is_representative: false, is_response_required: false }, {}), 'member');
  assert.equal(phase({ decision: 'ACCEPTED', is_response_required: false }, {}), 'waiting');
  for (const now of [NOW, Date.parse(LATER) + 60_000]) {
    assert.equal(phase({ status: 'DRIVER_PENDING', decision: 'ACCEPTED' }, { dispatch_status: 'WAITING_DRIVER' }, now), 'searching');
  }
  assert.equal(phase({ status: 'CLOSED', close_reason: 'REP_REJECTED' }, { dispatch_status: 'SEARCHING' }), 'declined');
  assert.equal(phase({ status: 'CLOSED', close_reason: 'REP_TIMEOUT' }, { dispatch_status: 'SEARCHING' }), 'expired');
  assert.equal(phase({ status: 'CLOSED', close_reason: 'CALL_CANCELED' }, { call_status: 'CANCELED', dispatch_status: 'ENDED' }), 'canceled');
  assert.equal(phase({ status: 'CLOSED', close_reason: 'RECHECK_FAILED' }, { dispatch_status: 'SEARCHING' }), 'closed');
  assert.equal(phase({ status: 'CONFIRMED', decision: 'ACCEPTED' }, { call_status: 'COMPLETED', dispatch_status: 'ENDED' }), 'ended');
});

test('실제 운행이 있고 상태가 모두 맞을 때만 배정으로 본다', () => {
  const done = { status: 'CONFIRMED', decision: 'ACCEPTED' as const };
  const assigned = { call_status: 'CONFIRMED', dispatch_status: 'ASSIGNED', trip: TRIP };
  assert.equal(phase(done, assigned), 'assigned');
  for (const change of [{ trip: null }, { trip: { ...TRIP, trip_id: '' } }, { trip: { ...TRIP, trip_id: ' ' } }, { trip: { ...TRIP, status: 'CANCELED' } },
    { call_status: 'PROVISIONAL' }, { call_status: 'REQUESTED' }]) {
    assert.equal(phase(done, { ...assigned, ...change }), 'mismatch', JSON.stringify(change));
  }
  assert.equal(phase(done, { ...assigned, call_status: 'BOARDED', trip: { ...TRIP, status: 'IN_PROGRESS' } }), 'assigned');
  assert.equal(phase(done, { call_status: 'CONFIRMED', dispatch_status: 'CONFIRMING' }), 'checking');
  assert.equal(phase({ ...done, status: 'DRIVER_PENDING' }, assigned), 'mismatch');
  assert.equal(phase({ ...done, decision: 'DECLINED' }, assigned), 'mismatch');
  assert.equal(isAssigned(ENTRY, proposal(done), dispatch({ ...assigned, call_id: 'call_2' }, done)), false);
});

test('새로고침은 진행 중인 제안에만 둔다', () => {
  const seen = (p: Partial<Proposal>, d: Partial<Dispatch>, isMatched = true) => ({ proposal: proposal(p), dispatch: dispatch(d), isMatched });
  assert.equal(isOngoing(seen({}, {}), ENTRY), true);
  assert.equal(isOngoing(seen({}, {}, false), ENTRY), false);
  assert.equal(isOngoing(seen({ status: 'CLOSED' }, {}), ENTRY), false);
  assert.equal(isOngoing(seen({}, { dispatch_status: 'ENDED' }), ENTRY), false);
});

test('절약액과 하차 순서', () => {
  assert.equal(savingText(15000, 9000), '6,000원');
  assert.equal(savingText(9000, 9000), '없음');
  const stops = [{ sequence: 2, arrival_seconds: 900, is_mine: true }, { sequence: 1, arrival_seconds: 600, is_mine: false }];
  assert.equal(dropoffText(stops), '2곳 중 2번째');
  assert.equal(dropoffText([]), '계산 중');
});
