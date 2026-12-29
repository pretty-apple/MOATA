import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  createPoolApi, type Dispatch, type FareEstimates, type LimitChanges, type LimitName, type Limits, type Matching, type MatchingReceipt, type Preferences,
  type Proposal,
} from './api.ts';
import {
  LIMITS, NO_DRAFT, OPTIONS, canEditMatching, canRespond, changedFields, checkAnswer, chooseLimit, createLatest, createLive, createMatchingEditor, createNotify,
  createOnce, createPendingKey, createPreferenceEditor, createProposalWrites, createVersions, dropoffText, failureOf, fareLine, isAgreed, isAssigned, isBehind, isDenied, isFareOf,
  isMatchingOver, isOngoing, isRefused, isSameProposal, isSupported, isUnsure, isWaitOpen, latestConfirmed, limitText, matchingChanges, matchingDeadline,
  matchingStatusOf, minutesText, phaseOf, proposalDeadline, radioKey, radioRefocus, radioTab, readBoth, readConfirmed, readFare, readLatestMatching, routeId,
  savingText, secondsLeft, secondsSince, sessionKey, type Confirmed, type FareRead, type Live, type MatchingDraft, type Seen, type Turn,
} from './state.ts';

const NOW = Date.parse('2026-12-28T10:00:00Z');
const LATER = '2026-12-28T10:00:30Z';
const ENTRY = { callId: 'call_1', proposalId: 'prop_1' };
const failed = (status: number) => Object.assign(new Error('안내'), { status, code: 'X' });
const tokenOf = (sid: string, exp: number) => ['h', Buffer.from(JSON.stringify({ sub: '회원', sid, exp })).toString('base64url'), 's'].join('.');

const preferences = (): Preferences => ({
  taxi_type: 'MEDIUM', gender_rule: 'SAME_GENDER', max_size: 3, walk_limit_minutes: 8, wait_limit_minutes: 15, detour_limit_minutes: 10,
});
const matching = (change: Partial<Matching> = {}): Matching => ({
  call_id: 'call_1', call_status: 'REQUESTED', matching_status: 'SEARCHING', elapsed_seconds: 300, wait_limit_at: '2026-12-28T10:10:00Z', remaining_seconds: 600,
  is_representative: true, state_version: 0, proposal: null,
  preferences: preferences(), ...change,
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
  await pool.readFareEstimates('p/1');
  await pool.readDispatch('a/b');
  await pool.respond('p/1', 2, 'DECLINED', 'k3');
  assert.deepEqual(sent, [
    ['GET', '/customer/me/pool-preferences'],
    ['PATCH', '/customer/me/pool-preferences', { body: { walk_limit_minutes: 3 }, idempotencyKey: 'k1' }],
    ['GET', '/customer/calls/a%2Fb%3Fc/matching'],
    ['PATCH', '/customer/calls/a%2Fb/preferences', { body: { version: 0, max_size: 2 }, idempotencyKey: 'k2' }],
    ['GET', '/customer/dispatch-proposals/p%2F1'],
    ['GET', '/customer/dispatch-proposals/p%2F1/fare-estimates'],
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

test('같은 제안을 다시 열어도 늦은 응답의 진행 상태와 오류, 재시도 키를 이어 쓴다', async () => {
  let nextKey = 0;
  const writes = createProposalWrites(() => `k${++nextKey}`);
  const writer = writes('prop_1');
  const seen: string[] = [];
  const detach = writer.bind({ reload: async () => void seen.push('old'), drop: () => assert.fail() });
  let fail!: (error: Error) => void;
  const response = new Promise<never>((_, reject) => { fail = reject; });
  const reloadEntry = async () => void seen.push('entry');
  const request = [1, 'ACCEPTED'];
  const pending = writer.write(request, (key) => { seen.push(key); return response; }, reloadEntry);
  detach();
  const reopened = writes('prop_1');
  reopened.bind({ reload: async () => void seen.push('current'), drop: () => assert.fail() });
  assert.equal(reopened.get().busy, true);
  await reopened.write(request, async () => assert.fail('응답 진행 중에는 다시 보내지 않는다'), reloadEntry);
  fail(failed(503));
  await pending;
  assert.deepEqual(reopened.get(), { busy: false, error: '안내' });
  assert.deepEqual(seen, ['k1', 'entry', 'current']);
  await reopened.write(request, async (key) => void seen.push(key), reloadEntry);
  assert.deepEqual(reopened.get(), { busy: false, error: '' });
  assert.deepEqual(seen, ['k1', 'entry', 'current', 'k1', 'entry', 'current']);
});

for (const status of [503, 200]) {
  test(`답변 ${status} 이후 화면이 교체되면 이전 조회와 무관하게 현재 조회를 기다린다`, async () => {
    let nextKey = 0;
    const writer = createProposalWrites(() => `k${++nextKey}`)('prop_1');
    const never = new Promise<void>(() => {});
    let startOld!: () => void;
    const oldStarted = new Promise<void>((resolve) => { startOld = resolve; });
    const unbindOld = writer.bind({
      reload: () => { startOld(); return never; },
      drop: () => assert.fail(),
    });
    const request = [1, 'ACCEPTED'];
    const pending = writer.write(request, async (key) => {
      assert.equal(key, 'k1');
      if (status === 503) throw failed(status);
    }, () => never);
    await oldStarted;

    let startCurrent!: () => void;
    let finishCurrent!: () => void;
    const currentStarted = new Promise<void>((resolve) => { startCurrent = resolve; });
    const currentRead = new Promise<void>((resolve) => { finishCurrent = resolve; });
    writer.bind({
      reload: () => { startCurrent(); return currentRead; },
      drop: () => assert.fail(),
    });
    unbindOld();
    await currentStarted;
    assert.deepEqual(writer.get(), { busy: true, error: '' });
    finishCurrent();
    await pending;
    assert.deepEqual(writer.get(), { busy: false, error: status === 503 ? '안내' : '' });
    await writer.write(request, async (key) => {
      assert.equal(key, status === 503 ? 'k1' : 'k2');
    }, async () => {});
  });
}

test('다른 제안과 새 호출 또는 로그인 범위에는 늦은 오류나 키가 남지 않는다', async () => {
  let nextKey = 0;
  const newKey = () => `k${++nextKey}`;
  const writes = createProposalWrites(newKey);
  const first = writes('prop_1');
  const next = writes('prop_2');
  const otherCallOrLogin = createProposalWrites(newKey)('prop_1');
  let dropped = 0;
  const read = { reload: async () => {}, drop: () => { dropped++; } };
  first.bind(read);
  await first.write([1, 'ACCEPTED'], async (key) => { assert.equal(key, 'k1'); throw failed(403); }, read.reload);
  assert.equal(dropped, 1);
  assert.deepEqual(first.get(), { busy: false, error: '안내' });
  for (const [writer, expected] of [[next, 'k2'], [otherCallOrLogin, 'k3'], [first, 'k4']] as const) {
    if (writer !== first) assert.deepEqual(writer.get(), { busy: false, error: '' });
    writer.bind(read);
    await writer.write([1, 'ACCEPTED'], async (key) => { assert.equal(key, expected); }, read.reload);
  }
});

// 편집값을 바꾸고 키에 알린다. 답이 오지 않은 저장만 흉내 내므로 settle은 부르지 않는다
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

type Read = number | Partial<Preferences>;

// 서버는 보낸 필드만 고치고, 처음 커밋한 키와 본문이 다시 오면 고치지 않고 첫 응답을 다시 준다. 편집기는 화면과 똑같이 조회에 잇는다
function preferenceScreen() {
  const server = {
    saved: preferences(),
    sent: [] as string[][],
    replies: [] as Preferences[], // 화면까지 온 저장 응답
    writes: [] as (number | 'lost')[], // 숫자는 커밋하지 않은 실패, lost는 커밋한 뒤 답만 잃은 것
    reads: [] as (Read | Promise<Read>)[], // 숫자는 실패, 값은 조회 직전에 다른 기기가 저장한 것, Promise는 늦는 조회
  };
  const committed = new Map<string, { bytes: string; reply: Preferences }>();
  const request = async (method: string, _path: string, options?: { body: object; idempotencyKey: string }) => {
    if (method === 'GET') {
      const next = (await server.reads.shift()) ?? {};
      if (typeof next === 'number') throw failed(next);
      Object.assign(server.saved, next);
      return { ...server.saved };
    }
    const { body, idempotencyKey: key } = options!;
    assert.equal(typeof body, 'object', '본문은 api가 한 번만 직렬화한다');
    const bytes = JSON.stringify(body);
    server.sent.push([key, bytes]);
    const next = server.writes.shift();
    if (typeof next === 'number') throw failed(next);
    if (!committed.has(key)) {
      Object.assign(server.saved, body);
      committed.set(key, { bytes, reply: { ...server.saved } });
    }
    const first = committed.get(key)!;
    if (first.bytes !== bytes) throw failed(409);
    if (next === 'lost') throw failed(0);
    server.replies.push(first.reply);
    return { ...first.reply };
  };

  let n = 0;
  const view: Live<Preferences> & { edits: LimitChanges; isSaving: boolean; error: string } = { seen: null, failure: null, busy: false, edits: {}, isSaving: false, error: '' };
  const login = { token: tokenOf('ses_1', 1) };
  const session = sessionKey(login.token);
  const editor = createPreferenceEditor(createPoolApi({ request } as never), () => `k${++n}`, (edits) => void (view.edits = edits), view.edits);
  const live = createLive<Preferences>(() => sessionKey(login.token) === session, (change) => void Object.assign(view, change));
  const load = () => live.load(editor.read);
  // 지금 그린 화면의 콜백. 보관해 두었다 부르면 낡은 화면에서 온 것이 된다
  const draw = () => {
    const screen = {
      seen: view.seen, edits: view.edits, isSaving: view.isSaving, isReady: !!view.seen && !view.busy && !view.failure,
      current: live.current, load, drop: live.drop,
    };
    return {
      isReady: screen.isReady,
      pick: (name: LimitName, value: number) => editor.edit(screen, chooseLimit(screen.seen!.value, screen.edits, name, value)),
      canSave: () => editor.canSave(screen),
      // usePreferences처럼 canSave를 지난 저장만 useTask의 잠금과 오류를 바꾼다. 막힌 저장도 편집기에 넘겨 스스로 거르는지 본다
      save: async () => {
        if (!editor.canSave(screen)) return editor.save(screen);
        Object.assign(view, { isSaving: true, error: '' });
        try {
          await editor.save(screen);
        } catch (e) {
          view.error = (e as Error).message;
          throw e;
        } finally {
          view.isSaving = false;
        }
      },
    };
  };
  const pick = (name: LimitName, value: number) => draw().pick(name, value);
  const save = () => draw().save();
  return { server, view, login, live, draw, load, pick, save, trySave: () => save().catch(() => {}) };
}

async function openScreen() {
  const screen = preferenceScreen();
  await screen.load();
  return screen;
}

test('답을 잃은 저장이 일부만 조회와 같아도, 고치지 않은 재시도는 다른 기기의 값을 덮지 않는다', async () => {
  for (const kept of LIMITS) {
    for (const lost of LIMITS.filter((name) => name !== kept)) {
      const { server, view, pick, trySave } = await openScreen();
      const [mine, other] = [kept, lost].map((name) => OPTIONS[name].find((value) => value !== server.saved[name])!);
      const elsewhere = OPTIONS[lost].find((value) => value !== other)!;
      pick(lost, other);
      pick(kept, mine);
      server.writes = ['lost'];
      server.reads = [{ [lost]: elsewhere }];
      await trySave();
      assert.deepEqual(view.edits, { [lost]: other });
      await trySave();
      assert.equal(server.sent.length, 2);
      assert.deepEqual(server.sent[1], server.sent[0], `${kept} ${lost}`);
      assert.deepEqual([server.saved[kept], server.saved[lost]], [mine, elsewhere]);
      assert.deepEqual([view.edits, view.seen?.value], [{}, server.saved]);
    }
  }
});

test('조회와 같아진 편집값은 이어진 조회에서 되살아나지 않고, 남은 것이 없으면 다시 보내지 않는다', async () => {
  const { server, view, load, pick, save, trySave } = await openScreen();
  pick('walk_limit_minutes', 5);
  pick('max_size', 2);
  server.writes = ['lost'];
  server.reads = [{ max_size: 3 }, { walk_limit_minutes: 3 }, { max_size: 2 }, { max_size: 3 }];
  await trySave();
  assert.deepEqual(view.edits, { max_size: 2 });
  await load();
  assert.deepEqual(view.edits, { max_size: 2 });
  await load();
  assert.deepEqual(view.edits, {});
  await load();
  await save();
  assert.deepEqual(view.edits, {});
  assert.equal(server.sent.length, 1);

  pick('max_size', 2);
  await save();
  assert.deepEqual(server.sent[1], ['k2', '{"max_size":2}'], '다시 고른 것은 새 저장이다');
});

test('결과를 모르는 저장은 같은 값을 다시 눌러도, 조회에 실패해도 처음 키와 본문으로 다시 보낸다', async () => {
  for (const status of [0, 408, 429, 500, 503]) {
    const { server, view, load, pick, trySave } = await openScreen();
    pick('max_size', 2);
    pick('walk_limit_minutes', 5);
    server.writes = [status, status];
    server.reads = [503];
    await trySave();
    assert.deepEqual(view.edits, { walk_limit_minutes: 5, max_size: 2 });
    await load();
    pick('walk_limit_minutes', 5);
    await trySave();
    await trySave();
    assert.deepEqual(server.sent, Array(3).fill(['k1', '{"walk_limit_minutes":5,"max_size":2}']), String(status));
    assert.deepEqual([server.saved.walk_limit_minutes, server.saved.max_size, view.edits], [5, 2, {}]);
  }
});

test('편집값을 바꾸거나 취소했다 다시 고르거나 서버가 거절하면 새 키와 지금 편집값으로 보낸다', async () => {
  const cases: [number, [LimitName, number][], string][] = [
    [503, [['walk_limit_minutes', 7]], '{"walk_limit_minutes":7}'],
    [503, [['walk_limit_minutes', 8], ['walk_limit_minutes', 5]], '{"walk_limit_minutes":5}'],
    [503, [['max_size', 2]], '{"walk_limit_minutes":5,"max_size":2}'],
    [400, [], '{"walk_limit_minutes":5}'],
    [409, [], '{"walk_limit_minutes":5}'],
  ];
  for (const [status, picks, body] of cases) {
    const { server, pick, save, trySave } = await openScreen();
    pick('walk_limit_minutes', 5);
    server.writes = [status];
    await trySave();
    for (const [name, value] of picks) pick(name, value);
    await save();
    assert.deepEqual(server.sent, [['k1', '{"walk_limit_minutes":5}'], ['k2', body]], `${status} ${body}`);
  }
});

test('저장에 성공하면 편집값과 키를 비우고 조회한 값만 보여 준다', async () => {
  const { server, view, pick, save } = await openScreen();
  pick('walk_limit_minutes', 5);
  server.reads = [{ walk_limit_minutes: 3 }];
  await save();
  assert.deepEqual([view.edits, view.seen?.value.walk_limit_minutes], [{}, 3]);
  pick('walk_limit_minutes', 5);
  await save();
  assert.deepEqual(server.sent.map(([key]) => key), ['k1', 'k2']);
});

test('저장이나 조회의 권한이 거절되면 화면과 편집값을 비운다', async () => {
  for (const status of [401, 403, 404]) {
    const { server, view, load, pick, save } = await openScreen();
    pick('walk_limit_minutes', 5);
    server.writes = [status];
    server.reads = [503];
    await assert.rejects(save(), { status });
    assert.deepEqual([view.seen, view.edits], [null, {}], `저장 ${status}`);
    await load();
    pick('walk_limit_minutes', 5);
    server.reads = [status];
    await load();
    assert.deepEqual([view.seen, view.edits], [null, {}], `조회 ${status}`);
    await load();
    pick('walk_limit_minutes', 5);
    await save();
    assert.deepEqual(server.sent.map(([key]) => key), ['k1', 'k2']);
  }
});

test('겹친 저장, 낡은 편집, 조회 중이거나 실패한 화면, 지원하지 않는 조건은 보내지 않는다', async () => {
  const twice = await openScreen();
  twice.pick('walk_limit_minutes', 5);
  const first = twice.save();
  const second = twice.save();
  twice.pick('max_size', 2);
  await Promise.all([first, second]);
  assert.deepEqual([twice.server.sent, twice.view.edits], [[['k1', '{"walk_limit_minutes":5}']], {}]);

  const { server, view, draw, load, pick, save } = await openScreen();
  await save();
  const old = draw();
  pick('walk_limit_minutes', 5);
  old.pick('max_size', 2);
  assert.deepEqual(view.edits, { walk_limit_minutes: 5 }, '앞서 그린 화면에서 온 편집이다');
  const loading = load();
  await save();
  await loading;
  server.reads = [503];
  await load();
  await save();
  server.reads = [{ taxi_type: 'LARGE' }];
  await load();
  await save();
  assert.deepEqual(server.sent, []);
});

test('편집값이 바뀌기 전에 그린 저장 버튼은 보내지 않는다. 취소했다 다시 골라 값이 같아져도 낡은 화면이다', async () => {
  const cases: [[LimitName, number][], LimitChanges][] = [
    [[['max_size', 2]], { walk_limit_minutes: 5, max_size: 2 }],
    [[['walk_limit_minutes', 8], ['walk_limit_minutes', 5]], { walk_limit_minutes: 5 }],
  ];
  for (const [picks, edits] of cases) {
    const { server, view, draw, pick, save } = await openScreen();
    pick('walk_limit_minutes', 5);
    const old = draw();
    assert.equal(old.canSave(), true);
    for (const [name, value] of picks) pick(name, value);
    assert.equal(old.canSave(), false);
    await old.save();
    old.pick('wait_limit_minutes', 5);
    assert.deepEqual([server.sent, view.edits], [[], edits]);
    await save();
    assert.deepEqual(server.sent, [['k1', JSON.stringify(edits)]], '지금 화면의 저장은 그대로 된다');
  }
});

test('다시 조회하기 전에 그린 화면은 값이 같아도 저장하거나 고치지 못하고, 결과를 모르는 저장의 키와 본문도 남긴다', async () => {
  const { server, view, draw, load, pick, save } = await openScreen();
  pick('walk_limit_minutes', 5);
  const old = draw();
  server.writes = [503];
  await assert.rejects(old.save(), { status: 503 });
  assert.deepEqual(view.edits, { walk_limit_minutes: 5 });
  await old.save();
  old.pick('max_size', 2);
  assert.deepEqual([server.sent.length, view.edits], [1, { walk_limit_minutes: 5 }]);

  const beforeLoad = draw();
  await load();
  assert.equal(beforeLoad.canSave(), false);
  await beforeLoad.save();
  beforeLoad.pick('max_size', 2);
  assert.deepEqual([server.sent.length, view.edits], [1, { walk_limit_minutes: 5 }]);
  await save();
  assert.deepEqual(server.sent, Array(2).fill(['k1', '{"walk_limit_minutes":5}']));
});

test('조회 중이거나 조회에 실패한 동안에는 앞서 그린 화면도 지금 화면도 편집값과 키를 바꾸지 못한다', async () => {
  const { server, view, draw, load, pick, save, trySave } = await openScreen();
  pick('walk_limit_minutes', 5);
  server.writes = [503];
  await trySave();
  const old = draw();
  const tryAll = async () => {
    for (const screen of [old, draw()]) {
      assert.equal(screen.canSave(), false);
      screen.pick('walk_limit_minutes', 8);
      screen.pick('max_size', 2);
      await screen.save();
    }
    assert.deepEqual([server.sent.length, view.edits], [1, { walk_limit_minutes: 5 }]);
  };
  server.reads = [503];
  const loading = load();
  for (const screen of [old, draw()]) screen.pick('max_size', 2);
  assert.deepEqual(view.edits, { walk_limit_minutes: 5 });
  assert.equal(draw().canSave(), false);
  await loading;
  await tryAll();
  await load();
  await save();
  assert.deepEqual(server.sent, Array(2).fill(['k1', '{"walk_limit_minutes":5}']));
});

test('저장 중에 그린 화면은 조회가 끝나 있어도, 저장이 풀린 뒤 편집값과 키와 오류를 바꾸거나 보내지 못한다', async () => {
  for (const late of [{}, 403, 503]) {
    const { server, view, draw, load, pick, save } = await openScreen();
    pick('walk_limit_minutes', 5);
    let finish!: (read: Read) => void;
    server.writes = ['lost'];
    server.reads = [new Promise<Read>((done) => (finish = done)), { walk_limit_minutes: 3 }];
    const before = draw();
    const saving = assert.rejects(before.save(), { status: 0 });
    before.pick('max_size', 2);
    await before.save();
    await new Promise((done) => setTimeout(done, 5));
    assert.equal(server.reads.length, 1, '저장 뒤의 조회가 먼저 시작돼 늦고 있다');
    await load();
    const held = draw();
    assert.deepEqual([view.isSaving, held.isReady, view.seen?.value.walk_limit_minutes], [true, true, 3]);

    finish(late);
    await saving;
    const now = () => [server.sent, view.edits, view.isSaving, view.error, view.failure];
    const kept = [[['k1', '{"walk_limit_minutes":5}']], { walk_limit_minutes: 5 }, false, '안내', null];
    assert.deepEqual(now(), kept);
    assert.equal(held.canSave(), false, JSON.stringify(late));
    held.pick('max_size', 2);
    held.pick('walk_limit_minutes', 3);
    await held.save();
    assert.deepEqual(now(), kept, JSON.stringify(late));

    await save();
    assert.deepEqual(server.sent[1], server.sent[0], '지금 화면의 재시도는 처음 키와 본문 그대로다');
    assert.deepEqual(server.replies, [{ ...preferences(), walk_limit_minutes: 5 }], '서버는 첫 응답을 다시 준다');
    assert.deepEqual([view.seen?.value, view.edits, view.error], [{ ...preferences(), walk_limit_minutes: 3 }, {}, ''], '화면은 최신 조회를 쓴다');
    pick('max_size', 2);
    await save();
    assert.deepEqual(server.sent[2], ['k2', '{"max_size":2}']);
  }
});

test('로그인이 바뀌었거나 지원하지 않는 조건이면 지금 그린 화면에서도 고치거나 저장하지 못한다', async () => {
  for (const change of ['login', 'taxi']) {
    const { server, view, login, draw, load, pick } = await openScreen();
    pick('walk_limit_minutes', 5);
    if (change === 'login') login.token = tokenOf('ses_2', 1);
    else {
      server.reads = [{ taxi_type: 'LARGE' }];
      await load();
    }
    const screen = draw();
    assert.equal(screen.canSave(), false, change);
    screen.pick('max_size', 2);
    await screen.save();
    assert.deepEqual([server.sent, view.edits], [[], { walk_limit_minutes: 5 }], change);
  }
});

test('편집기는 화면이 처음 그린 편집값에서 시작해 첫 편집을 막지 않는다', async () => {
  const { view, live, pick } = preferenceScreen();
  const first = view.edits;
  await live.load(async () => preferences());
  assert.equal(view.edits, first, '편집기를 거치지 않은 조회라 처음 편집값 그대로다');
  pick('walk_limit_minutes', 5);
  assert.deepEqual(view.edits, { walk_limit_minutes: 5 });
});

test('토큰만 갱신되면 같은 저장을 잇고, 다시 로그인하면 앞의 저장을 보내지 않는다', async () => {
  const { server, view, login, load, pick, save, trySave } = await openScreen();
  pick('walk_limit_minutes', 5);
  server.writes = [503, 503];
  await trySave();
  login.token = tokenOf('ses_1', 2);
  await trySave();
  assert.deepEqual(server.sent.map(([key]) => key), ['k1', 'k1']);
  login.token = tokenOf('ses_2', 1);
  await load();
  await save();
  assert.equal(server.sent.length, 2);
  assert.deepEqual(view.edits, { walk_limit_minutes: 5 }, '앞 세션의 화면은 PoolSession이 통째로 버린다');
});

type MatchingRead = number | Partial<Matching>;

// 서버는 키와 본문이 처음과 같으면 첫 결과를 다시 주고, 아니면 순번이 다를 때 409로 거절한다. 편집기는 매칭 화면과 똑같이 조회에 잇는다
async function openMatching(state_version = 1) {
  const server = {
    now: matching({ state_version }),
    sent: [] as string[][],
    writes: [] as (number | 'lost')[], // 숫자는 커밋하지 않은 실패, lost는 커밋한 뒤 답만 잃은 것
    reads: [] as (MatchingRead | Promise<MatchingRead>)[], // 숫자는 실패, 값은 조회 직전에 바뀐 서버 상태, Promise는 늦는 조회
    receipts: [] as unknown[], // 아무것도 고치지 않고 그대로 줄 저장 응답. Promise는 늦는 응답
  };
  const committed = new Map<string, { bytes: string; receipt: MatchingReceipt }>();
  const request = async (method: string, path: string, options?: { body: { version: number }; idempotencyKey: string }) => {
    if (method === 'GET') {
      const next = (await server.reads.shift()) ?? {};
      if (typeof next === 'number') throw failed(next);
      Object.assign(server.now, next);
      return structuredClone(server.now);
    }
    assert.equal(path, '/customer/calls/call_1/preferences');
    const { body, idempotencyKey: key } = options!;
    const bytes = JSON.stringify(body);
    server.sent.push([key, bytes]);
    const next = server.writes.shift();
    if (typeof next === 'number') throw failed(next);
    if (server.receipts.length) return server.receipts.shift();
    if (!committed.has(key)) {
      const { version, ...changes } = body;
      if (version !== server.now.state_version) throw failed(409);
      server.now.preferences = { ...server.now.preferences, ...changes };
      server.now.state_version++;
      committed.set(key, { bytes, receipt: { call_id: 'call_1', state_version: server.now.state_version } });
    }
    const first = committed.get(key)!;
    if (first.bytes !== bytes) throw failed(409);
    if (next === 'lost') throw failed(0);
    return { ...first.receipt };
  };

  let n = 0;
  const pool = createPoolApi({ request } as never);
  const view: Live<Matching> & { draft: MatchingDraft; isSaving: boolean; error: string; notices: number } = {
    seen: null, failure: null, busy: false, draft: NO_DRAFT, isSaving: false, error: '', notices: 0,
  };
  const screenIs = { focused: true, token: tokenOf('ses_1', 1) };
  const versions = createVersions();
  const isActive = () => screenIs.focused && sessionKey(screenIs.token) === 'ses_1';
  const editor = createMatchingEditor({
    read: (turn) => readLatestMatching(() => pool.readMatching('call_1'), versions('ses_1', 'call_1'), turn),
    change: (version, changes, key) => pool.changeMatching('call_1', version, changes, key),
    accept: () => versions(sessionKey(screenIs.token), 'call_1'),
    top: () => versions.top('ses_1', 'call_1'),
  }, 'call_1', () => `k${++n}`, (draft) => void (view.draft = draft), view.draft);
  const live = createLive<Matching>(isActive, (change) => void Object.assign(view, change));
  const notify = createNotify(isActive, () => void view.notices++);
  const load = () => live.load(editor.read);
  // 지금 그린 화면의 콜백. 보관해 두었다 부르면 낡은 화면에서 온 것이 된다
  const draw = () => {
    const screen = {
      seen: view.seen, draft: view.draft, isSaving: view.isSaving, isReady: !!view.seen && !view.busy && !view.failure && live.current() === view.seen,
      current: live.current, load, drop: live.drop, notify,
    };
    return {
      isReady: screen.isReady,
      pick: (name: LimitName, value: number) => editor.edit(screen, chooseLimit(screen.seen!.value.preferences, screen.draft.changes, name, value)),
      canSave: () => editor.canSave(screen),
      save: async () => {
        if (!editor.canSave(screen)) return editor.save(screen);
        Object.assign(view, { isSaving: true, error: '' });
        try {
          await editor.save(screen);
        } catch (e) {
          view.error = (e as Error).message;
          throw e;
        } finally {
          view.isSaving = false;
        }
      },
    };
  };
  const pick = (name: LimitName, value: number) => draw().pick(name, value);
  const save = () => draw().save();
  await load();
  return { server, view, screenIs, versions, draw, load, pick, save, trySave: () => save().catch(() => {}) };
}

test('답을 잃은 호출 조건 저장 뒤 다른 기기가 바꿨으면, 일부가 같아도 편집을 모두 버리고 새로 고르기 전에는 보내지 않는다', async () => {
  for (const kept of LIMITS) {
    for (const lost of LIMITS.filter((name) => name !== kept)) {
      const { server, view, load, pick, save, trySave } = await openMatching(1);
      const saved = preferences();
      const pickable = (name: LimitName) => OPTIONS[name].filter((value) => value !== saved[name] && (name !== 'wait_limit_minutes' || value > 5));
      const [mine, other] = [pickable(kept)[0], pickable(lost)[0]];
      pick(kept, mine);
      pick(lost, other);
      server.writes = ['lost'];
      server.reads = [{ state_version: 3, preferences: { ...saved, [kept]: mine } }];
      await trySave();
      const name = `${kept} ${lost}`;
      assert.deepEqual([view.draft.changes, view.draft.isDropped], [{}, true], name);
      assert.deepEqual(view.seen?.value.preferences, { ...saved, [kept]: mine }, '최신 조회값을 보여 준다');
      await save();
      await load();
      await save();
      assert.deepEqual([server.sent.length, view.draft.isDropped], [1, true], name);

      pick(lost, other);
      assert.equal(view.draft.isDropped, false);
      await save();
      assert.deepEqual(server.sent[1], ['k2', JSON.stringify({ version: 3, [lost]: other })], name);
    }
  }
});

test('답을 잃은 호출 조건 저장이 모두 반영됐으면 다시 고르라고 하지 않고, 보내기 전의 편집도 순번이 바뀌면 버린다', async () => {
  const done = await openMatching();
  done.pick('walk_limit_minutes', 5);
  done.server.writes = ['lost'];
  await done.trySave();
  assert.deepEqual([done.view.draft.changes, done.view.draft.isDropped, done.view.seen?.value.preferences.walk_limit_minutes], [{}, false, 5]);
  await done.save();
  assert.equal(done.server.sent.length, 1);

  const unsent = await openMatching(4);
  unsent.pick('walk_limit_minutes', 5);
  unsent.server.reads = [{ state_version: 6 }];
  await unsent.load();
  assert.deepEqual([unsent.view.draft.changes, unsent.view.draft.isDropped], [{}, true]);
  await unsent.save();
  assert.deepEqual(unsent.server.sent, []);
});

test('순번과 편집이 그대로인 호출 조건 재시도는 처음 키와 본문 그대로 보낸다. 순번 0도 보낸다', async () => {
  for (const status of [0, 408, 429, 500, 503]) {
    const { server, view, load, pick, save, trySave } = await openMatching(0);
    pick('max_size', 2);
    pick('walk_limit_minutes', 5);
    server.writes = [status];
    server.reads = [503];
    await trySave();
    await save();
    assert.deepEqual([server.sent.length, view.notices], [1, 1], '조회에 실패한 동안에는 다시 보내지 않는다');
    await load();
    pick('walk_limit_minutes', 5);
    await save();
    assert.deepEqual(server.sent, Array(2).fill(['k1', '{"version":0,"walk_limit_minutes":5,"max_size":2}']), String(status));
    assert.deepEqual([view.draft.changes, view.draft.isDropped, view.notices, view.seen?.value.state_version], [{}, false, 2, 1]);
  }
});

test('순번이 같아도 조회한 조건이 달라져 보낼 내용이 바뀌면, 고치지 않은 채로 새 요청을 보내지 않는다', async () => {
  const { server, view, pick, save, trySave } = await openMatching();
  pick('walk_limit_minutes', 5);
  pick('max_size', 2);
  server.writes = [503];
  server.reads = [{ preferences: { ...preferences(), walk_limit_minutes: 5 } }];
  await trySave();
  await save();
  assert.deepEqual([server.sent.length, view.draft.changes, view.draft.isDropped], [1, {}, true]);
});

test('호출 조건을 고치거나 취소했다 다시 고르거나 서버가 거절하면 새 키로 보낸다', async () => {
  const cases: [number, [LimitName, number][], string][] = [
    [503, [['walk_limit_minutes', 7]], '{"version":1,"walk_limit_minutes":7}'],
    [503, [['walk_limit_minutes', 8], ['walk_limit_minutes', 5]], '{"version":1,"walk_limit_minutes":5}'],
    [503, [['max_size', 2]], '{"version":1,"walk_limit_minutes":5,"max_size":2}'],
    [400, [], '{"version":1,"walk_limit_minutes":5}'],
    [409, [], '{"version":1,"walk_limit_minutes":5}'],
  ];
  for (const [status, picks, body] of cases) {
    const { server, pick, save, trySave } = await openMatching();
    pick('walk_limit_minutes', 5);
    server.writes = [status];
    await trySave();
    for (const [name, value] of picks) pick(name, value);
    await save();
    assert.deepEqual(server.sent, [['k1', '{"version":1,"walk_limit_minutes":5}'], ['k2', body]], `${status} ${body}`);
  }
});

test('순번이 달라 409로 거절된 뒤에는 다시 조회할 때까지 막고, 조회하면 편집을 버린다', async () => {
  const { server, view, load, pick, save } = await openMatching();
  pick('walk_limit_minutes', 5);
  server.now.state_version = 3;
  server.reads = [503];
  await assert.rejects(save(), { status: 409 });
  const draft = view.draft;
  pick('max_size', 2);
  await save();
  assert.deepEqual([server.sent.length, view.notices], [1, 1]);
  assert.equal(view.draft, draft);
  await load();
  await save();
  assert.deepEqual([server.sent.length, view.draft.changes, view.draft.isDropped], [1, {}, true]);
});

test('편집을 취소하고 새 순번을 조회해 같은 값을 다시 골라도, 앞서 그린 화면의 편집과 저장은 아무것도 바꾸지 않는다', async () => {
  const { server, view, draw, load, pick, save } = await openMatching(4);
  const olds = [draw()];
  pick('walk_limit_minutes', 5);
  olds.push(draw());
  assert.equal(olds[1].canSave(), true);
  pick('walk_limit_minutes', 8);
  olds.push(draw());
  server.reads = [{ state_version: 6 }];
  await load();
  assert.equal(view.draft.isDropped, false, '취소한 편집은 버린 것이 아니다');
  olds.push(draw());
  pick('walk_limit_minutes', 5);
  view.error = '앞의 오류';
  const { draft } = view;
  for (const old of olds) {
    assert.equal(old.canSave(), false);
    old.pick('max_size', 2);
    old.pick('walk_limit_minutes', 7);
    await old.save();
    assert.equal(view.draft, draft);
    assert.deepEqual([server.sent, view.error, view.notices], [[], '앞의 오류', 0]);
  }
  await save();
  assert.deepEqual(server.sent, [['k1', '{"version":6,"walk_limit_minutes":5}']], '막힌 저장은 키도 만들지 않는다');
});

test('다른 화면이 더 높은 순번을 보면 다시 조회할 때까지 호출 조건을 고치거나 보내지 않는다', async () => {
  const { server, view, versions, draw, load, pick, save } = await openMatching(4);
  pick('walk_limit_minutes', 5);
  const { draft } = view;
  versions('ses_2', 'call_1')({ call_id: 'call_1', state_version: 9 });
  assert.equal(draw().canSave(), true, '다른 로그인의 순번은 막지 않는다');
  versions('ses_1', 'call_1')({ call_id: 'call_1', state_version: 5 });
  assert.equal(isBehind(view.seen!.value, versions.top('ses_1', 'call_1')), true);
  pick('max_size', 2);
  await save();
  assert.deepEqual([server.sent, view.draft === draft], [[], true]);
  server.reads = [{ state_version: 5 }];
  await load();
  assert.equal(isBehind(view.seen!.value, versions.top('ses_1', 'call_1')), false);
  assert.deepEqual([view.draft.changes, view.draft.isDropped], [{}, true]);
});

test('호출 조건 저장은 연타해도 한 번이고, 저장 중에 그린 화면은 저장이 풀린 뒤에도 쓰지 못한다', async () => {
  const twice = await openMatching();
  twice.pick('walk_limit_minutes', 5);
  await Promise.all([twice.save(), twice.save()]);
  assert.deepEqual([twice.server.sent.length, twice.view.notices], [1, 1]);

  const { server, view, draw, load, pick, trySave, save } = await openMatching();
  pick('walk_limit_minutes', 5);
  let finish!: (read: MatchingRead) => void;
  server.writes = [503];
  server.reads = [new Promise<MatchingRead>((done) => (finish = done))];
  const saving = trySave();
  await new Promise((done) => setTimeout(done, 5));
  assert.equal(server.reads.length, 0, '저장 뒤의 조회가 먼저 시작돼 늦고 있다');
  await load();
  const held = draw();
  assert.deepEqual([view.isSaving, held.isReady], [true, true]);
  finish({});
  await saving;
  const { draft } = view;
  assert.equal(held.canSave(), false);
  held.pick('max_size', 2);
  await held.save();
  assert.equal(view.draft, draft);
  assert.deepEqual([server.sent.length, view.error, view.notices], [1, '안내', 1]);
  await save();
  assert.deepEqual(server.sent[1], server.sent[0]);
});

test('떠난 화면, 바뀐 로그인, 대표가 아니거나 찾는 중이 아닌 호출에서는 조건을 고치거나 보내지 못한다', async () => {
  for (const change of ['focus', 'login'] as const) {
    const { server, view, screenIs, draw, pick } = await openMatching();
    pick('walk_limit_minutes', 5);
    const { draft } = view;
    const old = draw();
    if (change === 'focus') screenIs.focused = false;
    else screenIs.token = tokenOf('ses_2', 1);
    for (const screen of [old, draw()]) {
      screen.pick('max_size', 2);
      await screen.save();
      assert.deepEqual([screen.canSave(), server.sent, view.draft === draft, view.notices], [false, [], true, 0], change);
    }
  }
  for (const change of [{ is_representative: false }, { matching_status: 'PROPOSED' }, { call_status: 'CANCELED' }, { remaining_seconds: 0 }]) {
    const { server, view, load, pick, save } = await openMatching();
    server.reads = [change];
    await load();
    pick('walk_limit_minutes', 5);
    await save();
    assert.deepEqual([server.sent, view.draft.changes], [[], {}], JSON.stringify(change));
  }
});

test('그린 뒤에 시간이 지나 닫힌 대기 시간이나 마감은 누를 때 다시 본다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const { server, view, draw, pick } = await openMatching();
  t.mock.timers.setTime(NOW + 299_000);
  pick('wait_limit_minutes', 10);
  const waiting = draw();
  assert.equal(waiting.canSave(), true);
  t.mock.timers.setTime(NOW + 300_000);
  assert.equal(waiting.canSave(), false);
  pick('wait_limit_minutes', 15);
  pick('wait_limit_minutes', 10);
  assert.deepEqual(view.draft.changes, {}, '취소한 뒤에는 이미 지난 10분을 다시 고르지 못한다');

  pick('walk_limit_minutes', 5);
  const screen = draw();
  assert.equal(screen.canSave(), true);
  t.mock.timers.setTime(NOW + 600_000);
  const { draft } = view;
  screen.pick('max_size', 2);
  await screen.save();
  assert.deepEqual([server.sent, view.draft === draft], [[], true]);
});

test('호출 조건 저장의 권한이 거절되면 화면과 편집을 비우고 알리며, 형식 오류는 알리지 않는다', async () => {
  for (const status of [401, 403, 404]) {
    const { server, view, pick, save } = await openMatching();
    pick('walk_limit_minutes', 5);
    server.writes = [status];
    server.reads = [503];
    await assert.rejects(save(), { status });
    assert.deepEqual([view.seen, view.draft.changes, view.draft.isDropped, view.notices], [null, {}, false, 1], String(status));
  }
  const { server, view, pick, trySave, load } = await openMatching();
  pick('walk_limit_minutes', 5);
  server.writes = [400];
  await trySave();
  assert.deepEqual([view.draft.changes, view.notices], [{ walk_limit_minutes: 5 }, 0]);
  server.reads = [403];
  await load();
  assert.deepEqual([view.seen, view.draft.changes, view.draft.isDropped], [null, {}, false]);
});

test('호출 조건 저장의 답이 오면 다시 조회하기 전에 번호를 기억해, 앞의 화면과 늦게 온 낮은 조회를 쓰지 않는다', async () => {
  const { server, view, versions, pick, save } = await openMatching(1);
  pick('walk_limit_minutes', 5);
  let finish!: (read: MatchingRead) => void;
  server.reads = [new Promise<MatchingRead>((done) => (finish = done))];
  const saving = save();
  await tick();
  const top = versions.top('ses_1', 'call_1');
  assert.deepEqual([top, isBehind(view.seen!.value, top), view.draft.changes, view.notices], [2, true, {}, 1], '조회는 아직 오지 않았다');

  const late = [matching({ state_version: 1 }), matching({ state_version: 2 })];
  const seen = await readLatestMatching(async () => late.shift()!, versions('ses_1', 'call_1'), { isCurrent: () => true, discard: () => {} });
  assert.deepEqual([seen.state_version, late.length], [2, 0], '저장 전에 시작한 조회는 버리고 다시 읽는다');
  finish({});
  await saving;
  assert.deepEqual([view.seen?.value.state_version, view.error], [2, '']);
});

test('바뀐 것이 없어 번호가 그대로인 답도, 이미 본 번호보다 낮은 재시도의 첫 응답도 성공이고 번호를 낮추지 않는다', async () => {
  const same = await openMatching(1);
  same.pick('walk_limit_minutes', 5);
  same.server.receipts = [{ call_id: 'call_1', state_version: 1 }];
  await same.save();
  assert.deepEqual([same.versions.top('ses_1', 'call_1'), same.view.draft.changes, same.view.error, same.view.notices], [1, {}, '', 1]);

  const { server, view, versions, pick, save, trySave } = await openMatching(1);
  pick('walk_limit_minutes', 5);
  server.writes = [503];
  await trySave();
  let reply!: (receipt: MatchingReceipt) => void;
  server.receipts = [new Promise<MatchingReceipt>((done) => (reply = done))];
  server.reads = [{ state_version: 5 }];
  const saving = save();
  versions('ses_1', 'call_1')({ call_id: 'call_1', state_version: 5 });
  reply({ call_id: 'call_1', state_version: 2 });
  await saving;
  assert.deepEqual(server.sent, Array(2).fill(['k1', '{"version":1,"walk_limit_minutes":5}']));
  assert.deepEqual([versions.top('ses_1', 'call_1'), view.seen?.value.state_version, view.draft.changes, view.error], [5, 5, {}, '']);
});

test('다른 호출이거나 번호가 잘못됐거나 보낸 번호보다 낮은 저장 응답은 성공으로 보지 않고, 번호를 기억하지 않으며 같은 키와 본문으로 다시 보낸다', async () => {
  const wrongs = [undefined, null, {}, { call_id: 'call_2', state_version: 9 }, { state_version: 9 }, ...[0, -1, 1.5, 1e20, '2', null, undefined].map((state_version) => ({ call_id: 'call_1', state_version }))];
  for (const wrong of wrongs) {
    const name = JSON.stringify(wrong) ?? 'undefined';
    const { server, view, versions, pick, save } = await openMatching(1);
    pick('walk_limit_minutes', 5);
    server.receipts = [wrong];
    await assert.rejects(save(), { message: '잠시 후 다시 시도해 주세요.' }, name);
    assert.deepEqual([versions.top('ses_1', 'call_1'), versions.top('ses_1', 'call_2'), view.draft.changes, view.notices], [1, 0, { walk_limit_minutes: 5 }, 1], name);
    await save();
    assert.deepEqual(server.sent, Array(2).fill(['k1', '{"version":1,"walk_limit_minutes":5}']), name);
    assert.deepEqual([versions.top('ses_1', 'call_1'), view.draft.changes, view.error], [2, {}, ''], name);
  }
});

test('저장 중에 로그인이 바뀌면 답의 번호는 보낸 로그인에만 남고, 거절된 저장은 번호를 남기지 않는다', async () => {
  const { server, view, versions, screenIs, pick, save } = await openMatching(1);
  pick('walk_limit_minutes', 5);
  let reply!: (receipt: MatchingReceipt) => void;
  server.receipts = [new Promise<MatchingReceipt>((done) => (reply = done))];
  const saving = save();
  screenIs.token = tokenOf('ses_2', 1);
  reply({ call_id: 'call_1', state_version: 2 });
  await saving;
  assert.deepEqual([versions.top('ses_1', 'call_1'), versions.top('ses_2', 'call_1'), view.notices], [2, 0, 0]);

  const member = await openMatching(1);
  member.pick('walk_limit_minutes', 5);
  member.server.writes = [403];
  await assert.rejects(member.save(), { status: 403 });
  assert.deepEqual([member.versions.top('ses_1', 'call_1'), member.view.draft.changes, member.server.sent.length], [1, {}, 1]);
});

test('라디오는 Space로 고르고 화살표로 꺼지지 않은 선택지를 돌며, 처리한 키만 스크롤을 막는다', () => {
  const press = (key: string, value: number, off: number[] = [], more = {}) => {
    let prevented = 0;
    const next = radioKey({ key, preventDefault: () => void prevented++, ...more }, [3, 5, 7], (one) => off.includes(one), value);
    return [next, prevented];
  };
  assert.deepEqual(press(' ', 5), [5, 1]);
  assert.deepEqual([press('ArrowRight', 3), press('ArrowDown', 7)], [[5, 1], [3, 1]]);
  assert.deepEqual([press('ArrowLeft', 7), press('ArrowUp', 3)], [[5, 1], [7, 1]]);
  assert.deepEqual([press('ArrowRight', 3, [5]), press('ArrowRight', 7, [3]), press('ArrowUp', 5, [3])], [[7, 1], [5, 1], [7, 1]]);
  assert.deepEqual([press('ArrowDown', 5, [5]), press('ArrowDown', 5, [3, 7])], [[7, 1], [5, 1]]);
  assert.deepEqual([press(' ', 5, [5]), press('ArrowDown', 5, [3, 5, 7])], [[null, 1], [null, 1]]);
  assert.deepEqual([press(' ', 5, [], { repeat: true }), press('ArrowDown', 5, [], { repeat: true })], [[null, 1], [null, 1]]);
  for (const key of ['Tab', 'Enter', 'a']) assert.deepEqual(press(key, 5), [null, 0], key);
  for (const more of [{ altKey: true }, { ctrlKey: true }, { metaKey: true }]) assert.deepEqual(press('ArrowLeft', 5, [], more), [null, 0]);
});

test('Tab은 고른 선택지로, 고를 수 없으면 꺼지지 않은 첫 선택지로만 들어간다', () => {
  const tab = (chosen: number | null, off: number[] = []) => radioTab([3, 5, 7], (one) => off.includes(one), chosen);
  assert.deepEqual([tab(5), tab(null), tab(4)], [5, 3, 3]);
  assert.deepEqual([tab(5, [5]), tab(3, [3]), tab(null, [3, 5])], [3, 5, 7]);
  assert.equal(tab(5, [3, 5, 7]), null);
});

test('묶음 안의 초점만 Tab 대상으로 옮기고, 밖에 있거나 이미 맞거나 모두 꺼졌으면 두고 본다', () => {
  const move = (name: LimitName, focused: number | null, chosen: number, off: number[] = []) =>
    radioRefocus(OPTIONS[name], radioTab(OPTIONS[name], (one) => off.includes(one), chosen), (one) => one === focused);
  assert.equal(move('walk_limit_minutes', 3, 8), 8, '조회로 선택이 바뀌었다');
  assert.equal(move('wait_limit_minutes', 5, 5, [5]), 10, '초점을 둔 선택지가 꺼졌다');
  assert.equal(move('walk_limit_minutes', null, 8), null);
  assert.equal(move('walk_limit_minutes', 8, 8), null);
  assert.equal(move('wait_limit_minutes', 5, 5, OPTIONS.wait_limit_minutes), null);
});

test('저장값을 단위와 함께 보여 준다', () => {
  assert.deepEqual([limitText('walk_limit_minutes', 5), limitText('max_size', 2), limitText('max_size', null)], ['5분', '2명', '정해지지 않음']);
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
  assert.equal(sessionKey(tokenOf('ses_1', 1)), sessionKey(tokenOf('ses_1', 2)));
  assert.notEqual(sessionKey(tokenOf('ses_1', 1)), sessionKey(tokenOf('ses_2', 1)));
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

test('조회는 시작할 때 보여 주던 값을 받고, 이미 버린 값은 받지 않는다', async () => {
  const live = createLive<string>(() => true, () => {});
  const shown: unknown[] = [];
  const read = (answer: (turn: Turn) => string) =>
    live.load(async (turn) => {
      shown.push(turn.shown);
      return answer(turn);
    });
  const fail = (status: number) => () => {
    throw failed(status);
  };
  await read(() => '앞');
  await read(fail(503));
  await read((turn) => {
    turn.discard();
    throw failed(503);
  });
  await read(() => '뒤');
  await read(fail(403));
  await read(() => '새');
  live.drop();
  await read(() => '끝');
  assert.deepEqual(shown, [null, '앞', '앞', null, '뒤', null, null]);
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

type Answers = (state_version: number) => [Partial<Proposal>, Partial<Dispatch>, object];
const respondable: Answers = () => [{}, { call_status: 'PROVISIONAL' }, {}];

// 제안 화면처럼 두 GET을 함께 조회하되, 각 GET의 답을 시험에서 따로 준다
function proposalScreenOf(versions = createVersions(), session = 'ses_1', callId = 'call_1', answersOf = respondable) {
  const entry = { callId, proposalId: 'prop_1' };
  const accept = versions(session, callId);
  const view: Live<Confirmed> = { seen: null, failure: null, busy: false };
  const live = createLive<Confirmed>(() => true, (change) => void Object.assign(view, change), true);
  type Answer = { done: (state_version: number) => void; fail: (e: unknown) => void };
  const gets: Record<'proposal' | 'dispatch', Answer[]> = { proposal: [], dispatch: [] };
  const get = <T>(name: 'proposal' | 'dispatch', valueOf: (state_version: number) => T) =>
    new Promise<T>((done, fail) => void gets[name].push({ done: (state_version) => done(valueOf(state_version)), fail }));
  const readProposal = () => get('proposal', (state_version) => proposal({ call_id: callId, state_version, ...answersOf(state_version)[0] }));
  const readDispatch = () =>
    get('dispatch', (state_version) => {
      const [, change, summary] = answersOf(state_version);
      return dispatch({ call_id: callId, state_version, ...change }, summary);
    });
  const load = () => live.load((turn) => readConfirmed(() => readBoth(accept, readProposal(), readDispatch()), entry, accept, turn));
  const answerBoth = (turn: number, state_version: number) => {
    gets.proposal[turn].done(state_version);
    gets.dispatch[turn].done(state_version);
  };
  const check = () => checkAnswer(entry, view.seen, live.current(), accept, NOW);
  const shown = () => view.seen?.value.proposal.state_version ?? null;
  // 제안 화면이 실제로 그리는 값. 화면처럼 가장 높은 번호를 함께 본다
  const drawn = () => view.seen && latestConfirmed(view.seen.value, versions.top(session, callId));
  const phaseNow = () => {
    const value = drawn();
    return value && phaseOf(value, entry, NOW);
  };
  return { view, gets, accept, load, answerBoth, check, shown, drawn, phaseNow, isLoading: live.isLoading };
}

const PAIRS = [['proposal', 'dispatch'], ['dispatch', 'proposal']] as const;

// 16까지는 배정, 17부터는 취소
const canceledAt17: Answers = (state_version) => {
  const done = { status: 'CONFIRMED', decision: 'ACCEPTED' as const };
  const call = state_version < 17 ? { call_status: 'CONFIRMED', dispatch_status: 'ASSIGNED', trip: TRIP } : { call_status: 'CANCELED', dispatch_status: 'ENDED' };
  return [{ ...done, is_response_required: false }, call, done];
};

test('배정을 보여 준 뒤 밀려난 조회의 한쪽만 더 높은 번호로 답해도, 타이머를 기다리지 않고 배정을 거두고 다시 조회하게 한다', async () => {
  for (const [higher, pair] of PAIRS) {
    for (const pairIs of ['늦음', '나중에 실패', '먼저 실패']) {
      const name = `${higher} ${pairIs}`;
      const versions = createVersions();
      const { view, gets, load, answerBoth, drawn, phaseNow } = proposalScreenOf(versions, 'ses_1', 'call_1', canceledAt17);
      const old = load();
      const latest = load();
      answerBoth(1, 16);
      await latest;
      if (pairIs === '먼저 실패') gets[pair][0].fail(failed(503));
      await tick();
      assert.equal(phaseNow(), 'assigned', name);

      const redrawn: unknown[] = [];
      const leave = versions.subscribe(() => redrawn.push(phaseNow()));
      gets[higher][0].done(17);
      await tick();
      assert.deepEqual(redrawn, ['mismatch'], `${name}: 번호를 본 순간 다시 그린다`);
      if (pairIs === '나중에 실패') gets[pair][0].fail(failed(503));
      await tick();
      const value = drawn()!;
      assert.deepEqual([value.isMatched, isOngoing(value, ENTRY), proposalDeadline(value), view.failure], [false, false, null, null], name);
      assert.deepEqual([phaseNow(), gets.proposal.length, gets.dispatch.length], ['mismatch', 2, 2], '끝났다고 짐작하지도, 스스로 다시 읽지도 않는다');

      leave();
      const again = load();
      answerBoth(2, 17);
      await again;
      assert.equal(phaseNow(), 'ended', name);
      gets[pair][0].done(16);
      await old;
      assert.deepEqual([phaseNow(), redrawn.length, gets.proposal.length], ['ended', 1, 3], name);
    }
  }
});

test('다른 화면이 본 더 높은 번호도 같은 로그인과 호출이면 보여 주던 배정과 마감을 바로 거둔다', async () => {
  const versions = createVersions();
  const { load, answerBoth, phaseNow } = proposalScreenOf(versions, 'ses_1', 'call_1', canceledAt17);
  const first = load();
  answerBoth(0, 16);
  await first;
  versions('ses_2', 'call_1')(matching({ state_version: 17 }));
  versions('ses_1', 'call_2')(matching({ call_id: 'call_2', state_version: 17 }));
  versions('ses_1', 'call_1')(matching({ state_version: 16 }));
  assert.equal(phaseNow(), 'assigned');
  versions('ses_1', 'call_1')(matching({ state_version: 17, call_status: 'CANCELED', matching_status: 'ENDED' }));
  assert.equal(phaseNow(), 'mismatch');

  const waiting: Confirmed = { proposal: proposal(), dispatch: dispatch(), isMatched: true };
  assert.equal(latestConfirmed(waiting, 4), waiting, '번호가 같으면 그대로 쓴다');
  assert.notEqual(proposalDeadline(waiting), null);
  assert.deepEqual([proposalDeadline(latestConfirmed(waiting, 5)), phaseOf(latestConfirmed(waiting, 5), ENTRY, NOW)], [null, 'mismatch']);
});

test('가장 높은 번호는 읽기만 해서는 바뀌지 않고, 높아졌을 때만 구독한 화면에 알린다', () => {
  const versions = createVersions();
  const accept = versions('ses_1', 'call_1');
  const top = () => versions.top('ses_1', 'call_1');
  let [first, second] = [0, 0];
  const leave = versions.subscribe(() => {
    first++;
    assert.equal(top(), 5, '알릴 때는 이미 새 번호다');
  });
  versions.subscribe(() => void second++);
  assert.deepEqual([top(), top(), first], [0, 0, 0]);
  accept({ call_id: 'call_1', state_version: 5 });
  for (const state_version of [5, 4, -1, 5.5, NaN]) accept({ call_id: 'call_1', state_version });
  accept({ call_id: 'call_2', state_version: 9 });
  assert.deepEqual([top(), first, second], [5, 1, 1]);
  leave();
  accept({ call_id: 'call_1', state_version: 6 });
  assert.deepEqual([top(), first, second], [6, 1, 2]);
  assert.deepEqual([versions.top('ses_2', 'call_1'), versions.top('ses_1', 'call_2')], [0, 0]);
});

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

const SEGMENTS = [
  { sequence: 1, fare_estimate_krw: 6000, rider_count: 3, my_amount_krw: 2000 },
  { sequence: 2, fare_estimate_krw: 5000, rider_count: 2, my_amount_krw: 2500 },
];
const estimates = (change: object = {}): FareEstimates => ({
  proposal_id: 'prop_1', version: 1, call_id: 'call_1', quote_id: `q_${'0a'.repeat(16)}`, solo_fare_estimate_krw: 15000, party_fare_estimate_krw: 9000,
  party_fare_cap_krw: 10000, saving_krw: 6000, my_fare_estimate_krw: 4500, segments: SEGMENTS, ...change,
});

test('견적은 이 제안의 것이고 금액과 구간이 서로 맞을 때만 쓴다', () => {
  const MAX = Number.MAX_SAFE_INTEGER;
  const segment = (change: object) => ({ segments: [SEGMENTS[0], { ...SEGMENTS[1], ...change }] });
  // 제안의 금액을 견적에 맞춰, 견적 안에서 어긋난 것만으로도 거절하는지 본다
  const isRight = (change: object) => {
    const fare = estimates(change);
    return isFareOf(fare, proposal({ solo_fare_est: fare.solo_fare_estimate_krw, pooled_fare_est: fare.party_fare_estimate_krw, fare_cap: fare.party_fare_cap_krw }));
  };
  for (const right of [{}, { party_fare_cap_krw: 9000 }, segment({ sequence: 5 }), { my_fare_estimate_krw: 0, segments: [{ ...SEGMENTS[0], my_amount_krw: 0 }] }]) {
    assert.equal(isRight(right), true, JSON.stringify(right));
  }
  const wrong: object[] = [
    { proposal_id: 'prop_2' }, { call_id: 'call_2' }, { version: 2 }, { version: '1' },
    ...[`q_${'0A'.repeat(16)}`, `q_${'0'.repeat(31)}`, `q_${'0'.repeat(33)}`, '0'.repeat(32), `q_${'g'.repeat(32)}`, `q_${'0'.repeat(32)}\n`, null, undefined].map((quote_id) => ({ quote_id })),
    { my_fare_estimate_krw: 4501 }, { party_fare_estimate_krw: 4000, saving_krw: 11000 }, { party_fare_cap_krw: 8999 }, { party_fare_cap_krw: null },
    { saving_krw: 5999 }, { saving_krw: '6000' }, { solo_fare_estimate_krw: 15000.5, saving_krw: 6000.5 }, { solo_fare_estimate_krw: MAX + 1, saving_krw: MAX + 1 - 9000 },
    { my_fare_estimate_krw: '4500' }, { segments: [] }, { segments: null }, { segments: [null] }, { segments: [...SEGMENTS].reverse() },
    segment({ sequence: 1 }), segment({ sequence: 0 }), segment({ sequence: 1.5 }), segment({ rider_count: 0 }), segment({ fare_estimate_krw: -1 }), segment({ my_amount_krw: 2499 }),
    segment({ my_amount_krw: '2500' }), { my_fare_estimate_krw: 1500, ...segment({ my_amount_krw: -500 }) },
    { solo_fare_estimate_krw: MAX, party_fare_estimate_krw: MAX, party_fare_cap_krw: MAX, saving_krw: 0, my_fare_estimate_krw: MAX,
      segments: [{ ...SEGMENTS[0], my_amount_krw: MAX }, { ...SEGMENTS[1], my_amount_krw: 1 }] },
  ];
  for (const change of wrong) assert.equal(isRight(change), false, JSON.stringify(change));
  for (const empty of [null, undefined]) assert.equal(isFareOf(empty, proposal()), false);
});

// 제안 화면처럼 제안을 받을 때마다 견적을 따로 조회한다. 제안과 배차는 server의 지금 값을 바로 주고, 견적의 답은 시험에서 준다
function fareScreenOf() {
  const server = { proposal: {} as Partial<Proposal>, dispatch: {} as Partial<Dispatch>, pairs: 0, isDown: false, gate: Promise.resolve() };
  const fares: { done: (value: FareEstimates) => void; fail: (e: unknown) => void }[] = [];
  const screen = { focused: true, token: tokenOf('ses_1', 1), isAnswering: false };
  const versions = createVersions();
  const accept = versions('ses_1', 'call_1');
  const isActive = () => screen.focused && sessionKey(screen.token) === 'ses_1';
  const view: Live<Confirmed> = { seen: null, failure: null, busy: true };
  const quote: Live<FareRead | null> = { seen: null, failure: null, busy: true };
  const live = createLive<Confirmed>(isActive, (change) => void Object.assign(view, change), true);
  const fareLive = createLive<FareRead | null>(isActive, (change) => void Object.assign(quote, change));

  const gets = (): [Promise<Proposal>, Promise<Dispatch>] => {
    server.pairs++;
    if (server.isDown) return [Promise.reject(failed(503)), Promise.reject(failed(503))];
    const mine = proposal(server.proposal);
    const { status, decision, expires_at, close_reason, state_version } = mine;
    return [Promise.resolve(mine), Promise.resolve(dispatch({ call_status: 'PROVISIONAL', state_version, ...server.dispatch }, { status, decision, expires_at, close_reason }))];
  };
  // 견적의 재확인은 번호를 기억하지 않는다. hold를 부르면 읽은 때의 값을 놓아줄 때까지 늦게 준다
  const pair = async () => {
    const [value] = await Promise.all([Promise.all(gets()), server.gate]);
    return value;
  };
  const hold = () => {
    let release!: () => void;
    server.gate = new Promise<void>((done) => (release = done));
    return release;
  };
  const fare = () => new Promise<FareEstimates>((done, fail) => void fares.push({ done, fail }));
  const usable = () => (screen.isAnswering ? null : live.current());
  const loadFare = () => fareLive.load((turn) => readFare(ENTRY, { fare, pair }, usable, accept, turn));
  const load = async () => {
    const before = view.seen;
    await live.load((turn) => readConfirmed(() => readBoth(accept, ...gets()), ENTRY, accept, turn));
    if (view.seen && view.seen !== before) void loadFare();
    await tick();
  };
  const answerFare = async (turn: number, change: object = {}) => {
    fares[turn].done(estimates(change));
    await tick();
  };
  const line = () => {
    const isReady = !!view.seen && !view.busy && !view.failure;
    return fareLine(ENTRY, view.seen, versions.top('ses_1', 'call_1'), quote.busy ? null : (quote.seen?.value ?? null), isReady && !screen.isAnswering, Date.now());
  };
  const check = () => checkAnswer(ENTRY, view.seen, live.current(), accept, Date.now());
  return { server, fares, screen, versions, view, quote, hold, load, loadFare, answerFare, line, check };
}

const DRIVER_WAIT: [Partial<Proposal>, Partial<Dispatch>] = [{ status: 'DRIVER_PENDING', decision: 'ACCEPTED', is_response_required: false }, { dispatch_status: 'WAITING_DRIVER' }];

test('견적은 맞는 제안을 받은 뒤에 조회하고, 제안을 다시 읽어 그대로일 때만 보여 준다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const stages: [Partial<Proposal>, Partial<Dispatch>][] = [[{}, {}], [{ is_representative: false, is_response_required: false }, {}], DRIVER_WAIT];
  for (const [p, d] of stages) {
    const { server, fares, quote, load, loadFare, answerFare, line } = fareScreenOf();
    Object.assign(server, { proposal: p, dispatch: d });
    await loadFare();
    assert.deepEqual([fares.length, quote.seen?.value, line()], [0, null, null], '화면에 들어올 때는 아직 제안이 없다');
    await load();
    assert.deepEqual([server.pairs, fares.length, line()], [1, 1, 'loading']);
    await answerFare(0);
    assert.deepEqual([server.pairs, fares.length, line()], [2, 1, 4500], JSON.stringify(p));
  }
});

test('답할 수 없거나 끝났거나 맞지 않는 제안의 견적은 조회하지 않는다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const done = { status: 'CONFIRMED', decision: 'ACCEPTED' as const };
  const cases: [Partial<Proposal>, Partial<Dispatch>][] = [
    [{ status: 'HELD' }, { dispatch_status: 'SEARCHING' }], [{ status: 'CLOSED' }, { dispatch_status: 'SEARCHING' }],
    [done, { call_status: 'CONFIRMED', dispatch_status: 'ASSIGNED', trip: TRIP }], [{}, { dispatch_status: 'WAITING_DRIVER' }], [{}, { state_version: 5 }],
    [{ version: 0 }, {}], [{ expires_at: '2026-12-28T10:00:00Z' }, {}], [{ expires_at: 'x' }, {}],
  ];
  for (const [p, d] of cases) {
    const { server, fares, load, line } = fareScreenOf();
    Object.assign(server, { proposal: p, dispatch: d });
    await load();
    assert.deepEqual([fares.length, line()], [0, null], JSON.stringify([p, d]));
  }
});

test('다시 조회하거나 답하는 중이거나 더 높은 번호를 보았거나 마감이 지나면 견적을 바로 거둔다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const { server, screen, versions, load, answerFare, line } = fareScreenOf();
  await load();
  await answerFare(0);
  assert.equal(line(), 4500);
  screen.isAnswering = true;
  assert.equal(line(), null);
  screen.isAnswering = false;
  t.mock.timers.setTime(Date.parse(LATER) - 1);
  assert.equal(line(), 4500);
  t.mock.timers.setTime(Date.parse(LATER));
  assert.equal(line(), null);
  t.mock.timers.setTime(NOW);

  const again = load();
  assert.equal(line(), null, '제안을 다시 조회하는 중이다');
  await again;
  assert.equal(line(), 'loading', '내용이 같아도 앞의 견적을 새 견적처럼 보여 주지 않는다');
  await answerFare(1);
  assert.equal(line(), 4500);
  versions('ses_2', 'call_1')({ call_id: 'call_1', state_version: 9 });
  assert.equal(line(), 4500);
  versions('ses_1', 'call_1')({ call_id: 'call_1', state_version: 5 });
  assert.equal(line(), null);
  server.proposal = { state_version: 5 };
  await load();
  assert.equal(line(), 'loading');
});

test('견적을 받는 사이 제안이 달라졌으면 번호나 금액 어느 쪽이든 견적만 숨기고, 재확인에서 본 번호는 기억하지 않는다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const cases: [Partial<Proposal>, Partial<Dispatch>][] = [
    [{ version: 2 }, {}], [{ is_representative: false }, {}], [{ is_response_required: false }, {}], [{ decision: 'ACCEPTED' }, {}],
    [{ expires_at: '2026-12-28T10:00:40Z' }, {}], DRIVER_WAIT, [{ proposal_id: 'prop_2' }, {}], [{ call_id: 'call_2' }, {}], [{}, { call_id: 'call_2' }],
    [{}, { call_status: 'REQUESTED' }], [{ state_version: 3 }, {}], [{ state_version: 5 }, {}], [{}, { state_version: 5 }],
    [{ solo_fare_est: 15001 }, {}], [{ pooled_fare_est: 9001 }, {}], [{ fare_cap: 10001 }, {}], [{ fare_cap: null }, {}], [{ fare_cap: undefined }, {}],
  ];
  for (const [i, [p, d]] of cases.entries()) {
    const { server, versions, view, load, answerFare, line, check } = fareScreenOf();
    await load();
    const shown = view.seen;
    Object.assign(server, { proposal: p, dispatch: d });
    await answerFare(0);
    const name = `${i} ${JSON.stringify([p, d])}`;
    assert.deepEqual([server.pairs, versions.top('ses_1', 'call_1'), line(), check()], [2, 4, 'failed', 'send'], name);
    assert.equal(view.seen, shown, name);
  }
});

test('ID와 version이 같아도 견적의 금액이 보여 주는 제안과 다르거나 제안에 금액이 없으면 견적만 확인하지 못한 것으로 알린다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const changes: Partial<Proposal>[] = [
    { solo_fare_est: 15001 }, { pooled_fare_est: 9001 }, { fare_cap: 10001 }, { fare_cap: null },
    { solo_fare_est: undefined }, { pooled_fare_est: undefined }, { fare_cap: undefined },
  ];
  for (const [i, change] of changes.entries()) {
    const { server, view, load, answerFare, line, check } = fareScreenOf();
    server.proposal = change;
    await load();
    const shown = view.seen;
    server.proposal = {};
    await answerFare(0);
    assert.equal(isFareOf(estimates(), proposal(change)), false, String(i));
    assert.deepEqual([server.pairs, line(), check(), view.failure], [1, 'failed', 'send', null], `${i}: 서버의 제안이 견적과 같아졌어도 화면의 금액과는 다르다`);
    assert.equal(view.seen, shown, String(i));
  }
});

test('견적의 재확인이 답하기 직전이나 답하는 중에 더 높은 번호로 늦게 와도 제안과 답은 그대로고, 번호는 제안 조회만 올린다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  for (const isAnswering of [false, true]) {
    const { server, screen, versions, view, hold, load, answerFare, line, check } = fareScreenOf();
    const top = () => versions.top('ses_1', 'call_1');
    await load();
    const shown = view.seen;
    let notices = 0;
    versions.subscribe(() => void notices++);
    const release = hold();
    server.proposal = { state_version: 5, decision: 'ACCEPTED', is_response_required: false };
    await answerFare(0);
    assert.deepEqual([server.pairs, line(), check()], [2, 'loading', 'send']);
    screen.isAnswering = isAnswering;
    release();
    await tick();
    assert.deepEqual([top(), notices, check(), line()], [4, 0, 'send', isAnswering ? null : 'failed'], String(isAnswering));
    assert.deepEqual([view.seen === shown, phaseOf(latestConfirmed(view.seen!.value, top()), ENTRY, NOW)], [true, 'respond'], String(isAnswering));

    await load();
    assert.deepEqual([top(), notices, view.seen?.value.proposal.state_version], [5, 1, 5], String(isAnswering));
  }
});

test('재확인한 제안이 그대로여도 그사이 제안을 새로 받았거나 더 높은 번호를 보았거나 마감이 지났거나 답하는 중이면 견적을 쓰지 않는다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const cases: [string, (one: ReturnType<typeof fareScreenOf>) => unknown, ReturnType<typeof fareLine>][] = [
    ['그대로', () => {}, 4500],
    ['새 제안', ({ load }) => load(), 'loading'],
    ['더 높은 번호', ({ versions }) => versions('ses_1', 'call_1')({ call_id: 'call_1', state_version: 5 }), null],
    ['마감', () => t.mock.timers.setTime(Date.parse(LATER)), 'failed'],
    ['답하는 중', ({ screen }) => void (screen.isAnswering = true), 'failed'],
  ];
  for (const [name, change, expected] of cases) {
    const one = fareScreenOf();
    await one.load();
    const release = one.hold();
    await one.answerFare(0);
    assert.deepEqual([one.server.pairs, one.line()], [2, 'loading'], name);
    await change(one);
    release();
    await tick();
    // 시각과 답하는 중을 되돌려, 표시할 때 가린 것이 아니라 견적 자체를 버렸는지 본다
    t.mock.timers.setTime(NOW);
    one.screen.isAnswering = false;
    assert.deepEqual([one.line(), !!one.quote.seen?.value?.fare], [expected, name === '그대로'], name);
  }
});

test('견적 조회나 확인에 실패하거나 견적이 맞지 않으면 견적만 실패로 알리고, 제안과 답은 그대로 두며 새로고침하면 다시 받는다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  for (const reason of [0, 401, 403, 404, 409, 503, 'wrong', 'pair'] as const) {
    const { server, fares, view, quote, load, answerFare, line, check } = fareScreenOf();
    await load();
    if (typeof reason === 'number') fares[0].fail(failed(reason));
    else {
      server.isDown = reason === 'pair';
      fares[0].done(estimates(reason === 'wrong' ? { version: 2 } : {}));
    }
    await tick();
    assert.deepEqual([line(), check(), view.failure, quote.failure], ['failed', 'send', null, null], String(reason));
    assert.equal(server.pairs, reason === 'pair' ? 2 : 1, '쓸 수 없는 견적이면 제안을 다시 읽지 않는다');

    server.isDown = false;
    await load();
    assert.equal(line(), 'loading', '앞의 실패를 새 제안의 실패로 보여 주지 않는다');
    await answerFare(1);
    assert.equal(line(), 4500, String(reason));
  }
});

test('앞선 제안에서 시작한 견적은 먼저 오든 늦게 오든 새 견적을 바꾸지 않는다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const newer = { my_fare_estimate_krw: 4000, segments: [{ ...SEGMENTS[0], my_amount_krw: 4000 }] };
  for (const isOldFirst of [true, false]) {
    const { server, fares, load, answerFare, line } = fareScreenOf();
    await load();
    await load();
    assert.deepEqual([server.pairs, fares.length], [2, 2]);
    if (isOldFirst) {
      await answerFare(0);
      assert.deepEqual([server.pairs, line()], [2, 'loading']);
    }
    await answerFare(1, newer);
    assert.equal(line(), 4000);
    if (!isOldFirst) await answerFare(0);
    assert.deepEqual([server.pairs, line()], [3, 4000], String(isOldFirst));
  }
});

test('견적을 받는 사이 화면을 떠나거나 로그인이 바뀌면 버리고 제안도 다시 읽지 않는다. 토큰만 갱신되면 이어서 쓴다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  for (const change of [{ focused: false }, { token: tokenOf('ses_2', 1) }]) {
    const { server, screen, quote, load, answerFare } = fareScreenOf();
    await load();
    Object.assign(screen, change);
    await answerFare(0);
    assert.deepEqual([server.pairs, quote.seen], [1, null], JSON.stringify(change));
  }
  const { screen, load, answerFare, line } = fareScreenOf();
  await load();
  screen.token = tokenOf('ses_1', 2);
  await answerFare(0);
  assert.equal(line(), 4500);
});

test('견적을 받는 사이 답을 보내면 제안을 다시 읽지 않고, 답이 끝나 새로 받은 제안의 견적만 보여 준다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const { server, fares, screen, versions, load, loadFare, answerFare, line } = fareScreenOf();
  await load();
  screen.isAnswering = true;
  server.proposal = { state_version: 5, decision: 'ACCEPTED', is_response_required: false };
  await answerFare(0);
  assert.deepEqual([server.pairs, versions.top('ses_1', 'call_1'), line()], [1, 4, null]);
  await load();
  assert.deepEqual([server.pairs, fares.length, line()], [2, 1, null], '답이 끝나기 전에는 견적을 조회하지 않는다');
  screen.isAnswering = false;
  assert.equal(line(), 'loading');
  void loadFare();
  await answerFare(1);
  assert.deepEqual([server.pairs, line()], [3, 4500]);
});

test('견적을 받는 사이 마감이 지나면 시각을 되돌려도 그 견적을 쓰지 않는다', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  const { load, quote, answerFare, line } = fareScreenOf();
  await load();
  t.mock.timers.setTime(Date.parse(LATER));
  await answerFare(0);
  assert.deepEqual([quote.seen?.value?.fare, line()], [null, null]);
  t.mock.timers.setTime(NOW);
  assert.equal(line(), 'failed');
});

test('절약액과 하차 순서', () => {
  assert.equal(savingText(15000, 9000), '6,000원');
  assert.equal(savingText(9000, 9000), '없음');
  const stops = [{ sequence: 2, arrival_seconds: 900, is_mine: true }, { sequence: 1, arrival_seconds: 600, is_mine: false }];
  assert.equal(dropoffText(stops), '2곳 중 2번째');
  assert.equal(dropoffText([]), '계산 중');
});
