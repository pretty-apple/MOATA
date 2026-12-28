import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createPoolApi, type LimitChanges, type LimitName, type Limits, type Preferences } from './api.ts';
import {
  changedFields, chooseLimit, createLatest, createLive, createPendingKey, failureOf,
  isDenied, isRefused, isSupported, sessionKey, type Live,
} from './state.ts';

const failed = (status: number) => Object.assign(new Error('안내'), { status, code: 'X' });

const preferences = (): Preferences => ({ taxi_type: 'MEDIUM', gender_rule: 'SAME_GENDER', max_size: 3, walk_limit_minutes: 8, wait_limit_minutes: 15, detour_limit_minutes: 10 });

test('기본 동승 조건을 읽고 저장할 때 쓰기에만 키를 붙인다', async () => {
  const sent: unknown[][] = [];
  const pool = createPoolApi({ request: async (...args: unknown[]) => void sent.push(args) } as never);
  await pool.readPreferences();
  await pool.savePreferences({ walk_limit_minutes: 3 }, 'k1');
  assert.deepEqual(sent, [
    ['GET', '/customer/me/pool-preferences'],
    ['PATCH', '/customer/me/pool-preferences', { body: { walk_limit_minutes: 3 }, idempotencyKey: 'k1' }],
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
  let saved: Limits = preferences();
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

test('저장값에서 바뀐 필드만 보낸다', () => {
  const saved = preferences();
  assert.deepEqual(changedFields(saved, { walk_limit_minutes: 8, max_size: 2 }), { max_size: 2 });
});

test('저장값으로 되돌린 편집값은 남지 않아 다른 기기의 저장값을 덮어쓰지 않는다', () => {
  const saved = preferences();
  let draft = chooseLimit(saved, {}, 'walk_limit_minutes', 5);
  assert.deepEqual(draft, { walk_limit_minutes: 5 });
  draft = chooseLimit(saved, draft, 'walk_limit_minutes', 8);
  assert.deepEqual(draft, {});
  const elsewhere = { ...saved, walk_limit_minutes: 3 };
  draft = chooseLimit(elsewhere, changedFields(elsewhere, draft), 'max_size', 2);
  assert.deepEqual(changedFields(elsewhere, draft), { max_size: 2 });
});

test('새 저장값이 따라잡은 편집값은 버려 다음 조회에서 되살아나지 않는다', () => {
  const saved = preferences();
  const caughtUp = changedFields({ ...saved, walk_limit_minutes: 5 }, { walk_limit_minutes: 5, max_size: 2 });
  assert.deepEqual(caughtUp, { max_size: 2 });
  assert.deepEqual(changedFields(saved, caughtUp), { max_size: 2 });
});

test('중형 동성 조건만 고칠 수 있다', () => {
  assert.equal(isSupported({ taxi_type: 'MEDIUM', gender_rule: 'SAME_GENDER' }), true);
  assert.equal(isSupported({ taxi_type: 'LARGE', gender_rule: 'SAME_GENDER' }), false);
  assert.equal(isSupported({ taxi_type: 'MEDIUM', gender_rule: 'ANY' }), false);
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

test('조회 실패 시 폐기 설정과 거절 여부에 따라 앞의 자료를 지운다', async () => {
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
