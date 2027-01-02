import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import ts from 'typescript';

import { ApiError, createApi } from '../../../../packages/shared/src/api.ts';
import { koreaTime } from '../../../../packages/shared/src/format.ts';
import * as recovery from '../call-recovery/recovery.ts';
import * as actions from './actions.ts';
import * as assignment from './assignment.ts';
import * as logic from './rematch-return.ts';
import type { Offer } from './rematch-return.ts';

type Node = { type: string; props: Record<string, any> };

/** 화면 파일을 바꿔 읽고 UI 부품은 이름만 남겨 그린 결과를 본다. */
function load(file: string, modules: Record<string, unknown>) {
  const { outputText } = ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'),
    { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 } });
  const jsx = (type: unknown, props: object) => ({ type, props });
  const all: Record<string, unknown> = { 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' },
    '@moata/shared': { Button: 'Button', Note: 'Note', Rows: 'Rows', Failure: 'Failure', koreaTime }, ...modules };
  const exports: Record<string, any> = {};
  new Function('require', 'exports', outputText)((name: string) => all[name] ?? assert.fail(name), exports);
  return exports;
}
const flat = (node: any): Node[] => Array.isArray(node) ? node.flatMap(flat)
  : node?.type === 'Fragment' ? flat(node.props.children)
  : typeof node?.type === 'function' ? flat(node.type(node.props)) : node ? [node] : [];

const { RematchPanel } = load('./rematch-panel.tsx', { './actions': actions, './rematch-return': logic });
const NOW = Date.parse('2026-12-29T07:00:00Z');
const offer: Offer = {
  call_id: 'C1', trip_id: 'T1', state_version: 4, situation: 'OTHER_PARTY_CANCELED', remaining_passenger_count: 1,
  party_fare_estimate_krw: null, party_fare_cap_krw: 9000, options: ['REMATCH'], decide_by: '2026-12-29T07:05:00Z',
};
let calls: string[] = [];
function draw(over: object = {}) {
  calls = [];
  const nodes = flat(RematchPanel({ offer, shown: { callId: 'C1', tripId: 'T1', version: 4 }, now: NOW, progress: { step: 'CHOOSING' },
    onPick: () => calls.push('pick'), onRecheck: () => calls.push('recheck'), ...over }));
  return {
    nodes,
    titles: nodes.filter((n) => n.type === 'Note').map((n) => n.props.title as string),
    buttons: nodes.filter((n) => n.type === 'Button'),
  };
}
const press = (button: Node) => button.props.onPress();

test('고를 수 있을 때만 다시 찾기를 보이고 기한을 알린다', () => {
  const { titles, buttons } = draw();
  assert.deepEqual(buttons.map((b) => b.props.title), ['택시 다시 찾기']);
  assert.match(titles.join(), /16:05/);
  press(buttons[0]);
  assert.deepEqual(calls, ['pick']);
  assert.deepEqual(draw({ offer: { ...offer, options: ['FREE_CANCEL'] } }).nodes, []);
});

test('기한 경과·시각 미확인·어긋난 배차에는 선택 대신 다시 확인만 준다', () => {
  for (const [over, title] of [
    [{ now: NOW + 300_000 }, /기한이 지났어요/], [{ now: null }, /시각을 확인/], [{ shown: { callId: 'C1', tripId: 'T0', version: 4 } }, /배차가 바뀌었/],
  ] as const) {
    const { titles, buttons } = draw(over);
    assert.match(titles.join(), title);
    assert.deepEqual(buttons.map((b) => b.props.title), ['배차 다시 확인']);
    press(buttons[0]);
    assert.deepEqual(calls, ['recheck']);
  }
});

test('기한이나 요금 상한이 빠지거나 잘못된 재탐색은 다시 확인만 준다', () => {
  for (const over of [{ decide_by: null }, { decide_by: 'x' }, { decide_by: '2027-02-30T07:00:00Z' }, { party_fare_cap_krw: null }, { party_fare_cap_krw: -1 }, { party_fare_cap_krw: 0.5 }]) {
    assert.deepEqual(draw({ offer: { ...offer, ...over } }).buttons.map((b) => b.props.title), ['배차 다시 확인'], JSON.stringify(over));
  }
});

test('선택지를 다시 읽기 전에도 미결·접수 안내와 다시 확인을 보인다', () => {
  assert.match(draw({ offer: null, progress: { step: 'UNKNOWN' } }).titles.join(), /확인하지 못했/);
  assert.match(draw({ offer: null, progress: { step: 'ACCEPTED', view: { stage: 'RECHECK', callId: 'C1' } } }).titles.join(), /확인하고 있어요/);
  assert.deepEqual(draw({ offer: null }).nodes, []);
});

test('보내는 중에는 누를 수 없고 결과를 모르면 다시 확인만 한다', () => {
  const sending = draw({ progress: { step: 'SENDING' } }).buttons;
  assert.equal(sending.length, 1);
  assert.equal(sending[0].props.busy, true);
  const unknown = draw({ progress: { step: 'UNKNOWN' } });
  assert.match(unknown.titles.join(), /확인하지 못했/);
  assert.deepEqual(unknown.buttons.map((b) => b.props.title), ['배차 다시 확인']);
});

test('접수 뒤에는 재탐색 화면 판정만 안내하고 이전 차량은 보이지 않는다', () => {
  const cases = [
    [{ stage: 'SEARCHING', callId: 'C1' }, /다시 찾고 있어요/, 0], [{ stage: 'WAITING', callId: 'C1' }, /다시 찾고 있어요/, 0],
    [{ stage: 'PROPOSAL', callId: 'C1', proposalId: 'N', expiresAt: '2026-12-29T07:01:00Z' }, /새 동승 제안/, 1],
    [{ stage: 'PICKUP', callId: 'C1', tripId: 'T2' }, /새 배정이 확정/, 1], [{ stage: 'RECHECK', callId: 'C1' }, /확인하고 있어요/, 1],
  ] as const;
  for (const [view, title, buttons] of cases) {
    const shown = draw({ progress: { step: 'ACCEPTED', view } });
    assert.match(shown.titles.join(), title);
    assert.equal(shown.buttons.length, buttons, view.stage);
    assert.doesNotMatch(JSON.stringify(shown.nodes), /T1|T2|차량/);
  }
});

test('만료·불완전한 제안과 이전 운행은 새 소식으로 알리지 않는다', () => {
  const proposal = { stage: 'PROPOSAL', callId: 'C1', proposalId: 'N', expiresAt: '2026-12-29T07:01:00Z' };
  for (const [view, now] of [
    [proposal, NOW + 60_000], [proposal, null], [{ ...proposal, expiresAt: 'x' }, NOW],
    [{ ...proposal, expiresAt: '2027' }, NOW], [{ ...proposal, expiresAt: '2027-02-30T07:01:00Z' }, NOW],
    [{ ...proposal, expiresAt: '2027-01-01T07:00:00+24:00' }, NOW], [{ ...proposal, proposalId: ' ' }, NOW],
    [{ stage: 'PICKUP', callId: 'C1', tripId: 'T1' }, NOW], [{ stage: 'PICKUP', callId: 'C1', tripId: '' }, NOW],
  ] as const) {
    const drawn = draw({ progress: { step: 'ACCEPTED', view }, now });
    assert.match(drawn.titles.join(), /확인하고 있어요/, JSON.stringify([view, now]));
    assert.deepEqual(drawn.buttons.map((b) => b.props.title), ['배차 다시 확인']);
  }
});

test('조회 실패와 끝난 호출은 확인 중과 구별한다', () => {
  for (const [view, title, buttons] of [
    [{ stage: 'FAILED', callId: 'C1', checkedAt: null }, /불러오지 못했어요/, 1],
    [{ stage: 'ENDED', callId: 'C1', status: 'CANCELED', reason: null }, /취소됐어요/, 0],
    [{ stage: 'ENDED', callId: 'C1', status: 'UNMATCHED', reason: null }, /택시를 찾지 못했어요/, 0],
    [{ stage: 'ENDED', callId: 'C1', status: 'COMPLETED', reason: null }, /종료됐어요/, 0],
    [{ stage: 'LEFT', callId: 'C1', status: 'NO_SHOW' }, /함께 타지 않아요/, 0],
    [{ stage: 'UNAVAILABLE', code: 'CALL_NOT_FOUND' }, /볼 수 없어요/, 0],
  ] as const) {
    const drawn = draw({ progress: { step: 'ACCEPTED', view } });
    assert.match(drawn.titles.join(), title, view.stage);
    assert.equal(drawn.buttons.length, buttons, view.stage);
  }
});

type Post = { path: string; body: unknown; idempotencyKey: string };
type Resend = () => boolean;
const SAVED = { call_id: 'C1', trip_id: 'T1', decision: 'REMATCH', call_status: 'REQUESTED' };
const ALL: Offer = { ...offer, options: ['REMATCH', 'DEPART_WITH_REMAINING', 'FREE_CANCEL'] };

/** key를 펼친 props 뒤에 쓰면 TS는 jsx 대신 react의 createElement를 부른다. React처럼 key는 props에서 빼고 children은 props에 담는다. */
function createElement(type: unknown, config: Record<string, unknown> | null, ...children: unknown[]) {
  const { key, ...props }: Record<string, unknown> = config ?? {};
  if (children.length) props.children = children.length === 1 ? children[0] : children;
  return { type, key, props };
}

/** 공용 화면 CallActions를 실제 코드로 띄운다. 훅과 통신만 대신한다. */
function mount(given: Offer = ALL) {
  let cells: any[] = [];
  let at = 0;
  let keys = 0;
  const useState = (initial: unknown) => {
    const i = at++;
    const mine = cells; // 내려간 화면의 늦은 갱신이 새 화면의 상태를 바꾸지 않는다
    if (!(i in mine)) mine[i] = initial;
    return [mine[i], (next: unknown) => (mine[i] = next)];
  };
  type Effect = () => () => void;
  /** 지금 떠 있는 화면의 효과. 초점 효과는 초점이 있을 때만 켜진다. */
  let effects: { run: Effect; isOnFocus: boolean; stop?: () => void }[] = [];
  let isFocused = true;
  const effectOf = (isOnFocus: boolean) => (run: Effect) => {
    const i = at++;
    if (i in cells) return;
    cells[i] = 'effect';
    effects.push({ run, isOnFocus, stop: isFocused || !isOnFocus ? run() : undefined });
  };
  const focus = (next: boolean) => {
    isFocused = next;
    for (const effect of effects.filter((e) => e.isOnFocus)) {
      effect.stop?.();
      effect.stop = next ? effect.run() : undefined;
    }
  };
  let shownKey: string | undefined;
  const unmount = () => {
    effects.forEach(({ stop }) => stop?.());
    effects = [];
    cells = [];
    shownKey = undefined;
    task = createTask(); // useTask도 화면마다 하나다. 앞 화면의 요청이 새 화면을 막지 않는다
  };
  /** version은 화면이 따로 조회한 배정의 버전이고, offer의 버전은 선택지 응답의 것이다. props는 승차 화면이 실제로 넘긴 값이다. */
  const server = {
    offer: given as Offer | Error, callId: 'C1', tripId: 'T1', version: 4, now: NOW, session: 1, post: async (_?: Resend): Promise<unknown> => SAVED, posts: [] as Post[], changes: 0, left: [] as string[],
    route: { name: 'calls/[callId]/pickup', params: { callId: 'C1' } }, props: {} as object, gets: {} as Record<string, unknown>, wait: Promise.resolve(),
  };
  const createTask = () => {
    const mine = {
      busy: false, error: '', last: Promise.resolve() as Promise<unknown>,
      run(work: () => Promise<unknown>) {
        if (mine.busy) return;
        Object.assign(mine, { busy: true, error: '' });
        mine.last = work().catch((e) => (mine.error = e.message)).finally(() => (mine.busy = false));
      },
    };
    return mine;
  };
  let task = createTask();
  const request = async (method: string, path: string, options: Omit<Post, 'path'> & { canResend: Resend }) => {
    if (method === 'GET') {
      await server.wait;
      if (path in server.gets) return structuredClone(server.gets[path]);
      if (server.offer instanceof Error) throw server.offer;
      return path.endsWith('/recovery-options') ? structuredClone(server.offer) : assert.fail(path);
    }
    server.posts.push({ path, body: options.body, idempotencyKey: options.idempotencyKey });
    return server.post(options.canResend);
  };
  const { CallActions, rematchOf } = load('./call-actions.tsx', {
    '@moata/shared': { ApiError, Button: 'Button', Check: 'Check', Failure: 'Failure', Note: 'Note', Rows: 'Rows', koreaTime,
      useIdempotencyKey: () => () => 'other-key', useSecondsLeft: () => null, useTask: () => task },
    'expo-crypto': { randomUUID: () => `key-${++keys}` }, 'expo-router': { useRouter: () => ({ dismissTo: (to: string) => server.left.push(to), push: (to: string) => server.left.push(to) }), useNavigationContainerRef: () => ({ getCurrentRoute: () => server.route }), useFocusEffect: effectOf(true) },
    react: { useState, useRef: (current: unknown) => useState({ current })[0], useCallback: (run: unknown) => run, useLayoutEffect: effectOf(false), createElement }, '../auth/api': { api: { clock: { now: () => server.now, past: () => server.now }, inSession: () => request }, useSession: () => ({ session: server.session, tokens: {} }) },
    '../call-recovery/recovery': recovery, './actions': actions, './rematch-panel': { RematchPanel }, './rematch-return': logic,
  });
  const look = () => {
    const element = CallActions({ callId: server.callId, tripId: server.tripId, version: server.version, onChange: () => server.changes++, ...server.props });
    if (shownKey !== undefined && shownKey !== element?.key) unmount(); // React처럼 key가 바뀌면 앞의 화면을 내리고 새로 띄운다
    shownKey = element?.key;
    at = 0;
    const nodes = flat(element);
    const of = (type: string) => nodes.filter((n) => n.type === type);
    return { buttons: of('Button'), checks: of('Check'), titles: of('Note').map((n) => n.props.title as string).join() };
  };
  const names = () => look().buttons.map((b) => b.props.title as string);
  const tap = async (title: string) => {
    press(look().buttons.find((b) => b.props.title === title) ?? assert.fail(`${title} 없음: ${names()}`));
    await task.last;
  };
  const held = () => rematchOf(server.session).heldOf('C1')?.status ?? null;
  return { server, get task() { return task; }, look, names, tap, held, rematchOf, open: () => tap('동승 일행 변경 · 재배차 확인'), remount: unmount, focus };
}

test('공용 화면은 재탐색을 한 번만 그리고 출발·무료 취소를 그대로 둔다', async () => {
  const screen = mount();
  await screen.open();
  const { buttons, checks } = screen.look();
  assert.deepEqual(checks.map((c) => c.props.label), ['남은 인원으로 출발 동의', '무료 취소']);
  assert.equal(buttons.filter((b) => /다시 찾기/.test(b.props.title)).length, 1);
  const without = mount({ ...ALL, options: ['DEPART_WITH_REMAINING', 'FREE_CANCEL'], decide_by: null });
  await without.open();
  assert.deepEqual([without.look().checks.length, without.names()], [2, ['선택 확인', '돌아가기']]);
});

test('재탐색 기한이 지나도 무료 취소는 고를 수 있다', async () => {
  const screen = mount();
  await screen.open();
  screen.server.now = NOW + 300_000;
  assert.match(screen.look().titles, /기한이 지났어요/);
  screen.look().checks[1].props.onChange();
  assert.equal(screen.look().buttons.find((b) => b.props.title === '무료 취소 확정')!.props.disabled, false);
  screen.server.post = async () => ({ call_id: 'C1', decision: 'FREE_CANCEL', call_status: 'CANCELED' });
  await screen.tap('무료 취소 확정');
  assert.deepEqual(screen.server.posts.map((p) => p.body), [{ decision: 'FREE_CANCEL', state_version: 4 }]);
  assert.deepEqual(screen.server.left, ['/']);
});

test('취소해서 새 호출이 막혔고 화면에 머물러 있을 때만 홈 위에 이용 제한을 연다', async () => {
  const later = new Date(NOW + 1000).toISOString();
  for (const [until, leave, isOpened] of [
    [null, null, false], [later, null, true], [new Date(NOW).toISOString(), null, false],
    [later, (screen: Screen) => (screen.server.route = { name: 'me/index', params: { callId: '' } }), false],
    // 배차 갱신이 먼저 와 버튼만 내려갔거나 호출 화면으로 바뀌었으면 떠난 것이 아니다
    [later, (screen: Screen) => screen.remount(), true],
    [later, (screen: Screen) => (screen.remount(), (screen.server.route.name = 'calls/[callId]/index')), true],
  ] as const) {
    const screen = mount();
    screen.server.gets = {
      '/customer/calls/C1': { call_id: 'C1', trip_id: 'T1', state_version: 4, status: 'CONFIRMED' },
      '/customer/calls/C1/cancellation-estimate': { can_cancel: true, fee_krw: 0, fee_reason: '', today_cancel_count: 2, will_be_restricted: !!until, restricted_until: until },
    };
    screen.server.post = async () => (leave?.(screen), { call_id: 'C1', call_status: 'CANCELED', restricted_until: until });
    await screen.tap('취소 비용 확인');
    screen.look().checks[0].props.onChange();
    await screen.tap('0원 확인 후 호출 취소');
    await new Promise(setImmediate); // 화면이 내려가면 tap이 앞 화면의 요청을 기다리지 않는다
    assert.deepEqual(screen.server.left, isOpened ? ['/', '/me/restrictions'] : ['/']);
  }
});

test('성공 응답만으로 화면을 옮기지 않고 배정을 다시 조회하게 한다', async () => {
  const screen = mount();
  await screen.open();
  const button = screen.look().buttons.find((b) => b.props.title === '택시 다시 찾기')!;
  press(button);
  press(button); // 연타
  await screen.task.last;
  assert.deepEqual(screen.server.posts, [{ path: '/customer/calls/C1/recovery-decisions', body: { decision: 'REMATCH', state_version: 4 }, idempotencyKey: 'key-1' }]);
  assert.deepEqual([screen.server.changes, screen.server.left], [1, []]);
  assert.match(screen.look().titles, /배차 상태를 확인하고 있어요/);
  assert.deepEqual([screen.names(), screen.look().checks], [['배차 다시 확인'], []]);
  await screen.tap('배차 다시 확인');
  assert.deepEqual([screen.server.changes, screen.server.posts.length], [2, 1]);
});

test('결과를 모르면 화면이 내려갔다 와도 같은 키와 본문으로, 로그인이 바뀌면 새 키로 보낸다', async () => {
  for (const broken of [async () => { throw new ApiError(0, 'NETWORK', '끊김'); }, async () => { throw new ApiError(500, 'X', '오류'); }, async () => ({ ...SAVED, call_id: 'C2' })]) {
    const screen = mount();
    await screen.open();
    screen.server.post = broken;
    await screen.tap('택시 다시 찾기');
    assert.match(screen.look().titles, /요청 결과를 확인하지 못했어요/);
    assert.deepEqual([screen.look().checks.length, screen.server.changes, screen.server.left], [0, 1, []]);
    screen.remount(); // 이전 배정을 숨기며 화면이 새로 열린다. 미결 안내와 다시 확인은 남는다
    assert.match(screen.look().titles, /요청 결과를 확인하지 못했어요/);
    assert.deepEqual(screen.names(), ['취소 비용 확인', '배차 다시 확인']);
    await screen.tap('배차 다시 확인');
    await screen.tap('택시 다시 찾기');
    await screen.tap('배차 다시 확인');
    screen.server.session = 2;
    screen.remount();
    await screen.open();
    await screen.tap('택시 다시 찾기');
    const [first, again, other] = screen.server.posts;
    assert.deepEqual(again, first);
    assert.equal(other.idempotencyKey, 'key-2');
  }
});

test('서버가 거절하면 이유를 알리고 선택지를 닫아 다시 읽게 하며, 다른 운행의 선택지는 보내지 않는다', async () => {
  const screen = mount();
  await screen.open();
  screen.server.post = async () => { throw new ApiError(409, 'STATE_VERSION_CONFLICT', '바뀜'); };
  await screen.tap('택시 다시 찾기');
  assert.deepEqual([screen.task.error, screen.server.changes, screen.names()], ['바뀜', 1, ['동승 일행 변경 · 재배차 확인', '취소 비용 확인']]);
  screen.server.offer = { ...ALL, state_version: 5 };
  screen.server.version = 5;
  screen.server.post = async () => SAVED;
  await screen.open();
  await screen.tap('택시 다시 찾기');
  assert.deepEqual(screen.server.posts.map((p) => [p.idempotencyKey, (p.body as { state_version: number }).state_version]), [['key-1', 4], ['key-2', 5]]);
  const moved = mount({ ...ALL, trip_id: 'T0' });
  await moved.open();
  assert.match(moved.look().titles, /배차가 바뀌었어요/);
  assert.ok(!moved.names().includes('택시 다시 찾기'));
  assert.equal(moved.server.posts.length, 0);
});

test('선택지의 버전을 화면이 따로 확인한 배정의 버전과 대조하고, 다르면 배정을 다시 읽게 한다', async () => {
  for (const state_version of [3, 5]) {
    const screen = mount({ ...ALL, state_version });
    await screen.open();
    assert.match(screen.look().titles, /배차가 바뀌었어요/, String(state_version));
    assert.deepEqual([screen.names().includes('택시 다시 찾기'), screen.server.changes, screen.server.posts.length], [false, 1, 0]);
    screen.server.version = state_version; // 배정 조회가 따라왔다
    assert.ok(screen.names().includes('택시 다시 찾기'));
  }
  const late = mount(); // 선택지를 연 뒤 배정만 새로 바뀌었다
  await late.open();
  late.server.version = 5;
  assert.ok(!late.names().includes('택시 다시 찾기'));
  const unknown = mount();
  unknown.server.version = undefined as never;
  await unknown.open();
  assert.ok(!unknown.names().includes('택시 다시 찾기'));
});

test('인증을 갱신하는 사이 기한이 지나거나 배정이 바뀌면 다시 보내지 않는다', async () => {
  for (const [change, expected] of [
    [() => {}, true], [(s: { now: number }) => (s.now = NOW + 300_000), false], [(s: { version: number }) => (s.version = 5), false],
  ] as [(s: object) => void, boolean][]) {
    const screen = mount();
    await screen.open();
    let answer: boolean | null = null;
    screen.server.post = async (canResend) => {
      change(screen.server);
      screen.look();
      answer = canResend!();
      return SAVED;
    };
    await screen.tap('택시 다시 찾기');
    assert.equal(answer, expected);
  }
});

/** 재탐색을 실제 공용 API로 보낸다. 첫 요청은 401이고, 토큰 갱신은 finish를 부를 때까지 끝나지 않는다. */
async function expire(screen: ReturnType<typeof mount>) {
  const sent: { key: string; body: unknown; token: string }[] = [];
  let begin = () => {};
  let finish = () => {};
  const refreshing = new Promise<void>((resolve) => (begin = resolve));
  const refreshed = new Promise<void>((resolve) => (finish = resolve));
  const api = createApi({
    app: 'customer', baseUrl: '', store: { read: async () => null, write: async () => {} },
    fetch: (async (url: string, { headers, body }: { headers: Record<string, string>; body: string }) => {
      if (url.endsWith('/customer/auth/tokens')) {
        begin();
        await refreshed;
        return Response.json({ data: { access_token: 'new', refresh_token: 'r2' } });
      }
      sent.push({ key: headers['Idempotency-Key'], body: JSON.parse(body), token: headers.Authorization });
      return sent.length === 1 ? Response.json({ error: 'TOKEN_EXPIRED', message: '만료' }, { status: 401 }) : Response.json({ data: SAVED });
    }) as never,
  });
  await api.setTokens({ access_token: 'old', refresh_token: 'r1' });
  screen.server.post = (canResend) => {
    const { path, body, idempotencyKey } = screen.server.posts.at(-1)!;
    return api.request('POST', path, { body, idempotencyKey, canResend });
  };
  return { sent, refreshing, finish };
}

type Screen = ReturnType<typeof mount>;
const MOVES: [string, (screen: Screen) => void, boolean][] = [
  ['그대로', (s) => void s.look(), true],
  ['다른 화면에 갔다가 갱신 전에 돌아옴', (s) => (s.focus(false), s.focus(true)), true],
  ['다른 화면이 위에 열림', (s) => s.focus(false), false],
  ['화면이 내려감', (s) => s.remount(), false],
  ['같은 배정의 새 화면', (s) => (s.remount(), void s.look()), false],
  ['다른 운행의 새 화면', (s) => ((s.server.tripId = 'T2'), void s.look()), false],
  ['다른 호출의 새 화면', (s) => ((s.server.callId = 'C2'), void s.look()), false],
];

test('인증을 갱신하는 사이 보낸 화면이 내려가거나 다른 운행·화면으로 바뀌면 다시 보내지 않는다', async () => {
  for (const [name, move, isResent] of MOVES) {
    const screen = mount();
    await screen.open();
    const { sent, refreshing, finish } = await expire(screen);
    const tapped = screen.tap('택시 다시 찾기');
    await refreshing;
    move(screen);
    finish();
    await tapped;
    const first = { key: 'key-1', body: { decision: 'REMATCH', state_version: 4 }, token: 'Bearer old' };
    assert.deepEqual(sent, isResent ? [first, { ...first, token: 'Bearer new' }] : [first], name);
    // 첫 요청은 401이라 저장되지 않았다. 보내지 않았으면 붙잡을 운행도 없다
    assert.equal(screen.held(), isResent ? 'DONE' : null, name);
  }
});

test('미결을 다시 보내다 화면이 바뀌어 멈추면 미결과 같은 키를 남긴다', async () => {
  for (const [name, move, isResent] of MOVES) {
    const screen = mount();
    await screen.open();
    screen.server.post = async () => { throw new ApiError(0, 'NETWORK', '끊김'); };
    await screen.tap('택시 다시 찾기');
    await screen.tap('배차 다시 확인');
    const { sent, refreshing, finish } = await expire(screen);
    const tapped = screen.tap('택시 다시 찾기');
    await refreshing;
    move(screen);
    finish();
    await tapped;
    assert.deepEqual([sent.length, screen.held()], isResent ? [2, 'DONE'] : [1, 'UNKNOWN'], name);
    if (isResent) continue;
    Object.assign(screen.server, { callId: 'C1', tripId: 'T1', post: async () => SAVED });
    screen.focus(true);
    screen.remount();
    await screen.tap('배차 다시 확인');
    await screen.tap('택시 다시 찾기');
    assert.deepEqual([screen.held(), new Set(screen.server.posts.map((p) => JSON.stringify(p))).size], ['DONE', 1], name);
  }
});

test('접수·미결 뒤에는 이전 운행을 붙잡고, 다시 보낸 요청의 인증 오류나 조회 오류로 풀지 않는다', async () => {
  const done = mount();
  await done.open();
  await done.tap('택시 다시 찾기');
  assert.equal(done.held(), 'DONE');
  done.remount();
  assert.deepEqual([done.names(), /확인하고 있어요/.test(done.look().titles)], [['배차 다시 확인'], true]);

  const screen = mount();
  await screen.open();
  screen.server.post = async () => { throw new ApiError(0, 'NETWORK', '끊김'); };
  await screen.tap('택시 다시 찾기');
  assert.equal(screen.held(), 'UNKNOWN');
  screen.remount();
  screen.server.offer = new ApiError(503, 'X', '실패');
  await screen.tap('배차 다시 확인');
  assert.deepEqual([screen.held(), screen.task.error, screen.names()], ['UNKNOWN', '실패', ['취소 비용 확인', '배차 다시 확인']]);
  screen.server.offer = ALL;
  for (const e of [new ApiError(401, 'X', ''), new ApiError(429, 'X', ''), new ApiError(409, 'NOT_RESENT', '')]) {
    await screen.tap('배차 다시 확인');
    screen.server.post = async () => { throw e; };
    await screen.tap('택시 다시 찾기');
    assert.equal(screen.held(), 'UNKNOWN', e.code + e.status);
  }
  await screen.tap('배차 다시 확인');
  screen.server.post = async () => { throw new ApiError(409, 'RECOVERY_OPTION_UNAVAILABLE', '닫힘'); };
  await screen.tap('택시 다시 찾기');
  assert.equal(screen.held(), null);
  assert.equal(new Set(screen.server.posts.map((p) => p.idempotencyKey)).size, 1);
});

test('미결인 채 재탐색이 닫혔거나 남은 인원 출발이 저장되면 붙잡던 운행을 풀고 배정을 다시 읽는다', async () => {
  const lost = async () => {
    const screen = mount();
    await screen.open();
    screen.server.post = async () => { throw new ApiError(0, 'NETWORK', '끊김'); };
    await screen.tap('택시 다시 찾기');
    screen.remount();
    screen.server.changes = 0;
    return screen;
  };
  const closed = await lost();
  closed.server.offer = { ...ALL, options: ['DEPART_WITH_REMAINING', 'FREE_CANCEL'], decide_by: null };
  await closed.tap('배차 다시 확인');
  assert.deepEqual([closed.held(), closed.server.changes, closed.look().checks.length], [null, 2, 2]);

  const departed = await lost();
  await departed.tap('배차 다시 확인');
  assert.equal(departed.held(), 'UNKNOWN');
  departed.look().checks[0].props.onChange();
  departed.server.post = async () => ({ call_id: 'C1', decision: 'DEPART_WITH_REMAINING', call_status: 'CONFIRMED' });
  await departed.tap('남은 인원으로 출발 동의 확정');
  assert.equal(departed.held(), null);
});

const tick = () => new Promise((resolve) => setImmediate(resolve));

/** 재탐색의 결과를 모르게 된 뒤 새로 열린 화면. */
async function leaveUnknown() {
  const screen = mount();
  await screen.open();
  screen.server.post = async () => { throw new ApiError(0, 'NETWORK', '끊김'); };
  await screen.tap('택시 다시 찾기');
  screen.remount();
  return screen;
}

/** 승차 화면을 실제 배정 조회와 재탐색 선택으로 띄운다. 이전 운행을 숨긴 화면만 그리므로 차량 안내의 부품은 이름도 두지 않는다. */
function mountPickup(screen: Screen) {
  const cells: unknown[] = [];
  let at = 0;
  const once = (make: () => unknown) => {
    const i = at++;
    if (!(i in cells)) cells[i] = make();
    return cells[i];
  };
  const server = { version: 4, reads: 0 };
  const request = async (_: string, path: string) => {
    server.reads++;
    if (!path.endsWith('/dispatch')) throw new ApiError(503, 'X', '실패');
    return {
      call_id: 'C1', call_status: 'CONFIRMED', dispatch_status: 'ASSIGNED', state_version: server.version, proposal: null,
      trip: { trip_id: 'T1', status: 'ASSIGNED', pickup_at: '2026-12-29T07:10:00Z', entrance: null, driver: { name: '기사' }, vehicle: { plate_number: '1', model: null, color: null } },
    };
  };
  let store!: ReturnType<typeof assignment.createAssignment>;
  let listen!: (event: object) => void;
  const { default: Pickup } = load('../../app/calls/[callId]/pickup.tsx', {
    '@moata/shared': { Button: 'Button', Failure: 'Failure', Note: 'Note', Rows: 'Rows', Screen: ({ children }: Node['props']) => children, color: {}, size: {}, koreaTime,
      useLive: (live: typeof store) => void once(() => ((store = live).open(), true)), useStream: (_app: string, _api: object, onEvent: typeof listen) => (listen = onEvent) },
    react: {
      useMemo: once, useCallback: (run: unknown) => run, useState: (initial: unknown) => [once(() => initial), () => {}], useEffect: (run: () => unknown) => void once(() => (run(), true)),
      useSyncExternalStore: (subscribe: (notify: () => void) => unknown, get: () => unknown) => (once(() => (subscribe(() => {}), true)), get()),
    },
    'react-native': { StyleSheet: { create: (styles: object) => styles } }, 'expo-location': {},
    'expo-router': { useRouter: () => ({}), useLocalSearchParams: () => ({ callId: 'C1' }) },
    '../../../features/auth/api': { api: { clock: {}, inSession: () => request }, useSession: () => ({ session: screen.server.session }) },
    '../../../features/pickup/call-actions': { CallActions: 'CallActions', rematchOf: screen.rematchOf }, '../../../features/pickup/assignment': assignment,
    '../../../features/pickup/arrival-received': { arrivalInbox: { end() {}, keepTrip() {} } },
    ...Object.fromEntries(['arrival', 'alternatives', 'ai-call', 'car-panel', 'driver-messages', 'changes', 'guide', 'share-location', 'walk', 'car-location', 'find', 'find-card', 'place', 'street', 'use-still', 'use-tracker'].map((name) => [`../../../features/pickup/${name}`, {}])),
    '../../../features/benefits/BenefitsLink': {}, '../../../features/riding/map': {}, '../../../features/ride-request/format': {}, '../../../features/riding/parts': {}, 'react-native-safe-area-context': {}, '../../../../assets/home/find.png': 1,
  });
  /** 승차 화면을 다시 그리고, 넘긴 값 그대로 공용 화면을 다시 그린다. */
  const redraw = () => {
    at = 0;
    screen.server.props = flat({ type: Pickup, props: {} }).find((n) => n.type === 'CallActions')?.props ?? assert.fail('재탐색 안내가 없다');
    screen.look();
  };
  redraw();
  return {
    server, redraw,
    load: () => store.load(),
    async hear(scope_id: string) {
      listen({ event_id: 'E5', type: 'boarding.updated', occurred_at: '2026-12-29T07:00:00Z', scope: 'CALL', scope_id, state_version: 5, data: {} });
      await store.settled();
    },
  };
}

const SEEN: [string, (pickup: ReturnType<typeof mountPickup>) => Promise<void>, boolean][] = [
  ['새 소식 없음', async () => {}, true],
  ['같은 버전을 다시 조회함', (p) => p.load(), true],
  ['다른 호출의 알림', (p) => p.hear('C2'), true],
  ['더 새 버전을 조회함', (p) => ((p.server.version = 5), p.load()), false],
  ['더 새 버전의 알림만 오고 조회는 아직 옛것임', (p) => p.hear('C1'), false],
];

test('미결을 다시 보내다 인증을 갱신하는 사이 승차 화면이 더 새 버전을 봤으면 옛 명령을 다시 보내지 않는다', async () => {
  for (const [name, see, isResent] of SEEN) {
    const screen = await leaveUnknown();
    const pickup = mountPickup(screen);
    await pickup.load();
    pickup.redraw();
    await screen.tap('배차 다시 확인');
    const { sent, refreshing, finish } = await expire(screen);
    const tapped = screen.tap('택시 다시 찾기');
    await refreshing;
    await see(pickup);
    pickup.redraw();
    finish();
    await tapped;
    assert.deepEqual([sent.length, screen.held()], isResent ? [2, 'DONE'] : [1, 'UNKNOWN'], name);
    // 보낸 것은 모두 처음 명령 그대로다. 본 버전으로 본문을 고치지 않는다
    for (const { key, body } of sent) assert.deepEqual([key, body], ['key-1', { decision: 'REMATCH', state_version: 4 }], name);
    if (isResent) continue;
    screen.server.offer = { ...ALL, state_version: 5 };
    await screen.tap('배차 다시 확인');
    assert.deepEqual([screen.held(), sent.length], [null, 1], `${name}: 다시 확인하면 풀린다`);
  }
});

test('미결을 다시 보내기 전에 승차 화면이 더 새 버전을 봤으면 조회를 더 하지 않고 막은 뒤 다시 확인을 남긴다', async () => {
  for (const [name, see, isSent] of SEEN) {
    const screen = await leaveUnknown();
    const pickup = mountPickup(screen);
    await pickup.load();
    pickup.redraw();
    await screen.tap('배차 다시 확인');
    await see(pickup);
    await tick();
    pickup.redraw();
    const { reads } = pickup.server;
    screen.server.post = async () => SAVED;
    await screen.tap('택시 다시 찾기');
    await tick();
    assert.deepEqual([screen.server.posts.length, screen.held()], isSent ? [2, 'DONE'] : [1, 'UNKNOWN'], name);
    assert.equal(new Set(screen.server.posts.map((p) => JSON.stringify(p))).size, 1, name);
    if (isSent) continue;
    assert.equal(pickup.server.reads, reads, name);
    assert.match(screen.look().titles, /요청 결과를 확인하지 못했어요/, name);
    assert.deepEqual(screen.names(), ['취소 비용 확인', '배차 다시 확인'], name);
  }
});

/** 미결을 다시 보낸다. 서버의 답은 succeed를 부를 때 온다. */
async function resend(screen: Screen) {
  await screen.tap('배차 다시 확인');
  let succeed = () => {};
  screen.server.post = () => new Promise((resolve) => (succeed = () => resolve(SAVED)));
  const tapped = screen.tap('택시 다시 찾기');
  return { tapped, succeed };
}

test('미결을 다시 보내는 사이 다시 들어온 화면은 앞 화면의 요청이 성공하면 배정을 더 조회하지 않고 접수로 바뀐다', async () => {
  const screen = await leaveUnknown();
  const { tapped, succeed } = await resend(screen);
  screen.remount();
  const pickup = mountPickup(screen);
  await pickup.load();
  screen.server.props = {}; // 배정을 다시 읽으라고 한 횟수를 센다
  assert.match(screen.look().titles, /요청 결과를 확인하지 못했어요/);
  const { changes } = screen.server;
  const { reads } = pickup.server;
  succeed();
  await tapped;
  await tick();
  assert.equal(screen.held(), 'DONE');
  assert.equal(screen.look().titles, '배차 상태를 확인하고 있어요');
  assert.deepEqual(screen.names(), ['배차 다시 확인']);
  assert.deepEqual([screen.server.changes - changes, pickup.server.reads - reads], [1, 0], '보낸 화면이 부른 한 번뿐이다');
  await screen.tap('배차 다시 확인');
  assert.deepEqual([screen.server.changes - changes, screen.server.posts.length], [2, 2]);
});

test('다시 들어온 화면이 선택지나 취소 비용을 열었거나 읽는 중이어도 앞 화면의 성공을 덮지 않는다', async () => {
  const opened: [string, (screen: Screen) => Promise<() => Promise<void>>][] = [
    ['선택지를 엶', async (s) => (await s.tap('배차 다시 확인'), async () => {})],
    ['취소 비용을 엶', async (s) => {
      s.server.gets = {
        '/customer/calls/C1': { call_id: 'C1', trip_id: 'T1', state_version: 4, status: 'CONFIRMED' },
        '/customer/calls/C1/cancellation-estimate': { can_cancel: true, fee_krw: 0, fee_reason: '', today_cancel_count: 0, will_be_restricted: false, restricted_until: null },
      };
      await s.tap('취소 비용 확인');
      assert.ok(s.names().includes('돌아가기'));
      return async () => {};
    }],
    ['선택지를 읽는 중', async (s) => {
      let answer = () => {};
      s.server.wait = new Promise((resolve) => (answer = resolve));
      s.server.offer = { ...ALL, state_version: 5, options: [] };
      const reading = s.tap('배차 다시 확인');
      return async () => (answer(), void (await reading));
    }],
  ];
  for (const [name, open] of opened) {
    const screen = await leaveUnknown();
    const { tapped, succeed } = await resend(screen);
    screen.remount();
    const finish = await open(screen);
    const { changes } = screen.server;
    succeed();
    await tapped;
    await finish();
    const { titles, checks } = screen.look();
    assert.deepEqual([titles, checks, screen.names()], ['배차 상태를 확인하고 있어요', [], ['배차 다시 확인']], name);
    assert.deepEqual([screen.server.changes - changes, screen.server.posts.length], [1, 2], name);
  }
});

test('앞 화면의 성공은 다른 운행·호출·로그인의 화면을 바꾸지 않는다', async () => {
  for (const other of [{ tripId: 'T2' }, { callId: 'C2' }, { session: 2 }]) {
    const screen = await leaveUnknown();
    const { tapped, succeed } = await resend(screen);
    Object.assign(screen.server, other);
    screen.look();
    succeed();
    await tapped;
    assert.deepEqual([screen.look().titles, screen.names()], ['', ['동승 일행 변경 · 재배차 확인', '취소 비용 확인']], JSON.stringify(other));
  }
});
