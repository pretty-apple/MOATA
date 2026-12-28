import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createPoolApi, type LimitChanges, type LimitName, type Limits, type Preferences } from './api.ts';
import {
  LIMITS, OPTIONS, changedFields, chooseLimit, createLatest, createLive, createPendingKey, createPreferenceEditor, failureOf,
  isDenied, isRefused, isSupported, limitText, radioKey, radioRefocus, radioTab, sessionKey, type Live,
} from './state.ts';

const failed = (status: number) => Object.assign(new Error('안내'), { status, code: 'X' });
const tokenOf = (sid: string, exp: number) => ['h', Buffer.from(JSON.stringify({ sub: '회원', sid, exp })).toString('base64url'), 's'].join('.');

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
