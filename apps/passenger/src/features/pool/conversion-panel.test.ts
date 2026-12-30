import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import ts from 'typescript';

import * as sharedApi from '../../../../packages/shared/src/api.ts';
import * as poolApi from './api.ts';
import * as comparisonLogic from './comparison.ts';
import * as conversionLogic from './conversion.ts';
import * as stateLogic from './state.ts';

const { NOTICE } = conversionLogic;
const { deadlineText, routeText } = comparisonLogic;
const NOW = Date.parse('2026-12-29T10:00:00Z');
const WAIT = '2026-12-29T10:10:00Z';
const [MATCHING, DETAIL, ESTIMATE, CONVERT, SAVE, TOKENS] = [
  'GET /calls/call_1/matching', 'GET /calls/call_1', 'GET /calls/call_1/conversion-estimates?target_mode=SOLO', 'POST /calls/call_1/conversions',
  'PATCH /calls/call_1/preferences', 'POST /auth/tokens',
];
const [ASK, COMPARE, PICK, CHANGE, RELOAD, AGAIN, CLOSE, RECHECK] = [
  '호출 방식 변경 금액 보기', '호출 방식 비교하기', '혼자 타기 금액 확인', '혼자 타기로 바꾸기', '새로고침', '금액 다시 확인', '닫기', '결과 다시 확인',
];

const matching = (change: object = {}) => ({
  call_id: 'call_1', call_status: 'REQUESTED', matching_status: 'SEARCHING', elapsed_seconds: 300, wait_limit_at: WAIT, remaining_seconds: 600,
  is_representative: true, state_version: 4, proposal: null, ...change,
  preferences: { taxi_type: 'MEDIUM', gender_rule: 'SAME_GENDER', max_size: 3, walk_limit_minutes: 8, wait_limit_minutes: 15, detour_limit_minutes: 10 },
});
// services/calls/detail.py가 주는 칸이다
const detail = (change: object = {}) => ({
  call_id: 'call_1', mode: 'EXTERNAL_POOL', status: 'REQUESTED', origin: null, destination: null, headcount: 1, requested_at: '2026-12-29T09:55:00Z',
  wait_limit_at: WAIT, state_version: 4, condition: null, agreed_cap_krw: null, trip_id: null, end_reason: null, ...change,
});
const estimate = (change: object = {}) => ({
  target_mode: 'SOLO', route_plan_id: null, route_version: null, total_fare_estimate_krw: 12000, my_fare_estimate_krw: 12000,
  calculated_at: '2026-12-29T10:00:00Z', quote_id: `cq_${'a'.repeat(32)}`, expires_at: '2026-12-29T10:01:00Z', ...change,
});
const receipt = () => ({ previous_call_id: 'call_1', call_id: 'call_2', mode: 'SOLO', status: 'REQUESTED' });
const offer = (change: object = {}) => ({
  mode: 'SOLO', fareKrw: 12000, seconds: 905, expiresAt: '2026-12-29T10:00:50Z', basisId: 'basis_1', headcount: 1, routePlanId: null, routeVersion: null, ...change,
});
const comparison = (change: object = {}): any => ({
  callId: 'call_1', version: 4, waitLimitAt: WAIT, options: [offer()],
  current: offer({ mode: 'EXTERNAL_POOL', fareKrw: 9000, seconds: 1200, expiresAt: '2026-12-29T10:00:40Z' }), ...change,
});
const tokensOf = (at: number) => ({
  access_token: ['h', Buffer.from(JSON.stringify({ sid: 'sid_1', at })).toString('base64url'), 's'].join('.'), refresh_token: `r${at}`,
});

class Refused extends Error {
  status: number;
  code: string;
  constructor(status: number, code = 'X') {
    super('안내');
    this.status = status;
    this.code = code;
  }
}

function later<T>() {
  let done!: (value: T) => void;
  let fail!: (e: Error) => void;
  const answer = new Promise<T>((resolve, reject) => { [done, fail] = [resolve, reject]; });
  return { answer, done, fail };
}

type Node = { type: any; props: Record<string, any>; key?: string };
type Hook = { value?: any; deps?: unknown[]; clean?: void | (() => void) };

/** 화면을 그리는 데 쓰는 만큼의 React. 효과는 그린 뒤 자식부터 실행하고, 상태가 바뀌면 다시 그린다. */
function createReact() {
  const mounted = new Map<string, Hook[]>();
  let visited = new Set<string>();
  let nodes: Node[] = [];
  let hooks: Hook[] = [];
  let at = 0;
  let isDirty = false;
  type Effect = { hook: Hook; run: () => void | (() => void) };
  let pending: Effect[] = [];
  let effects: Effect[] = [];

  const isSame = (one?: unknown[], other?: unknown[]) => !!one && !!other && one.length === other.length && one.every((value, i) => Object.is(value, other[i]));
  const next = (first: () => Hook): Hook => {
    const i = at++;
    if (!hooks[i]) hooks[i] = first();
    return hooks[i];
  };
  const useState = (initial: any) => {
    const hook = next(() => ({ value: typeof initial === 'function' ? initial() : initial }));
    return [hook.value, (change: any) => {
      const value = typeof change === 'function' ? change(hook.value) : change;
      if (Object.is(value, hook.value)) return;
      hook.value = value;
      isDirty = true;
    }];
  };
  const useRef = (initial: any) => next(() => ({ value: { current: initial } })).value;
  const useEffect = (run: Effect['run'], deps?: unknown[]) => {
    const hook = next(() => ({}));
    if (isSame(hook.deps, deps)) return;
    hook.deps = deps;
    pending.push({ hook, run });
  };
  const useCallback = (run: unknown, deps: unknown[]) => {
    const hook = next(() => ({ value: run, deps }));
    if (!isSame(hook.deps, deps)) Object.assign(hook, { value: run, deps });
    return hook.value;
  };
  const useSyncExternalStore = (subscribe: (notify: () => void) => () => void, get: () => unknown) => {
    const value = get();
    useEffect(() => {
      if (!Object.is(get(), value)) isDirty = true;
      return subscribe(() => { isDirty = true; });
    }, [subscribe]);
    return value;
  };

  function expand(node: any, path: string): void {
    if (Array.isArray(node)) return node.forEach((one, i) => expand(one, `${path}.${one?.key ?? i}`));
    if (!node || typeof node !== 'object') return;
    const { type, props, key } = node as Node;
    const here = `${path}/${typeof type === 'function' ? type.name : type}:${key ?? ''}`;
    if (typeof type !== 'function') {
      if (type !== 'Fragment') nodes.push(node);
      expand(props.children, here);
      expand(props.footer, `${here}~footer`);
      return;
    }
    visited.add(here);
    if (!mounted.has(here)) mounted.set(here, []);
    [hooks, at, pending] = [mounted.get(here)!, 0, []];
    const result = type(props);
    const mine = pending;
    expand(result, here);
    effects.push(...mine);
  }

  function draw(root: Node): Node[] {
    for (let turn = 0; turn < 50; turn++) {
      [isDirty, nodes, effects, visited] = [false, [], [], new Set()];
      expand(root, '');
      const queue = effects;
      for (const [path, own] of [...mounted]) {
        if (visited.has(path)) continue;
        own.forEach((hook) => hook.clean?.());
        mounted.delete(path);
      }
      queue.forEach(({ hook }) => hook.clean?.());
      queue.forEach(({ hook, run }) => { hook.clean = run(); });
      if (!isDirty) return nodes;
    }
    return assert.fail('그리기가 끝나지 않는다');
  }

  // 화면의 초점. 돌아올 때마다 등록한 순서대로 다시 실행한다
  let isFocused = true;
  const focused = new Set<{ run: Effect['run']; clean: ReturnType<Effect['run']> }>();
  const useFocusEffect = (run: Effect['run']) => useEffect(() => {
    const one = { run, clean: isFocused ? run() : undefined };
    focused.add(one);
    return () => {
      one.clean?.();
      focused.delete(one);
    };
  }, [run]);
  const setFocus = (on: boolean) => {
    isFocused = on;
    for (const one of focused) {
      one.clean?.();
      one.clean = on ? one.run() : undefined;
    }
  };
  return { react: { useState, useRef, useEffect, useCallback, useSyncExternalStore, Fragment: 'Fragment' }, draw, useFocusEffect, setFocus };
}

/** 화면 파일을 그대로 바꿔 읽는다. 타이머는 돌리지 않고 시험이 직접 다시 그린다. */
function load(file: string, modules: Record<string, unknown>): Record<string, any> {
  const { outputText } = ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'),
    { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 } });
  const exports: Record<string, any> = {};
  new Function('require', 'exports', 'setInterval', 'clearInterval', outputText)(
    (name: string) => modules[name] ?? assert.fail(name), exports, () => 0, () => {});
  return exports;
}

/**
 * 호출 화면이 만든 전환을 실제 매칭 화면에 넘겨 그린다. 서버 응답, 시각, 초점, 앱 상태만 대역이다.
 * 제품의 CAN_SUBMIT은 false 그대로 두고, isOpen일 때만 시험에서 연 값을 넣는다.
 */
function open({ isOpen = false, compare = null as null | ((basis: unknown) => Promise<unknown>) } = {}) {
  const { react, draw, useFocusEffect, setFocus } = createReact();
  const world = { now: NOW as number | null, resets: 0 };
  const requests: { name: string; key?: string; body?: string }[] = [];
  const opened: string[] = [];
  const answers: Record<string, () => unknown> = {
    [MATCHING]: () => matching(), [DETAIL]: () => detail(), [ESTIMATE]: () => estimate(), [CONVERT]: receipt,
    [SAVE]: () => ({ call_id: 'call_1', state_version: 4 }), [TOKENS]: () => tokensOf(2),
  };
  const send = async (url: string, init: any) => {
    const name = `${init.method} ${url.replace('/api/v1/customer', '')}`;
    requests.push({ name, key: init.headers['Idempotency-Key'], body: init.body });
    const reply = (status: number, data: unknown, error: string | null) => ({
      ok: status < 400, status, json: async () => ({ timestamp: '2026-12-29T10:00:00Z', data, error, message: '안내' }),
    });
    try {
      return reply(200, await (answers[name] ?? (() => assert.fail(name)))(), null);
    } catch (e) {
      if (e instanceof Refused) return reply(e.status, null, e.code);
      throw e;
    }
  };
  const real = sharedApi.createApi({ app: 'customer', baseUrl: '', store: { read: async () => null, write: async () => {} }, fetch: send as never });
  void real.setTokens(tokensOf(1));
  const api = { ...real, clock: { now: () => world.now, reset: () => void world.resets++ } };

  const listeners = new Set<(next: string) => void>();
  const AppState = {
    currentState: 'active',
    addEventListener(_: string, listener: (next: string) => void) {
      listeners.add(listener);
      return { remove: () => void listeners.delete(listener) };
    },
  };
  const setApp = (next: string) => {
    AppState.currentState = next;
    [...listeners].forEach((listener) => listener(next));
  };

  const jsx = (type: unknown, props: object, key?: string) => ({ type, props, key });
  const { createConversion } = conversionLogic;
  type Args = Parameters<typeof createConversion>;
  const opening = { ...conversionLogic, CAN_SUBMIT: true, createConversion: (...[a, b, c, d]: Args) => createConversion(a, b, c, d, true) };
  let keys = 0;
  const base = {
    react, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' }, 'react-native': { AppState, ActivityIndicator: 'ActivityIndicator' },
    'expo-crypto': { randomUUID: () => `key_${++keys}` }, 'expo-router': { Redirect: 'Redirect', useFocusEffect },
    '../auth/api': { api, useSession: () => ({ ready: true, tokens: react.useSyncExternalStore(real.subscribe, real.getTokens) }) },
    './api': poolApi, './comparison': comparisonLogic, './conversion': isOpen ? opening : conversionLogic, './state': stateLogic,
  };
  const ui = Object.fromEntries(['Amount', 'Button', 'Check', 'Failure', 'Heading', 'Note', 'Rows', 'Screen'].map((name) => [name, name]));
  const { useTask } = load('../../../../packages/shared/src/hooks.ts', { ...base, './api': sharedApi });
  const { useSecondsLeft } = load('../../../../packages/shared/src/live.ts', { ...base, './deadline': { keepFresh: () => () => {} } });
  const session = load('./session.tsx', { ...base, '@moata/shared': { ...ui, useTask } });
  const { MatchingScreen } = load('./matching.tsx', {
    ...base, '@moata/shared': { ...ui, useSecondsLeft }, './session': session,
    './controls': { LimitControls: 'LimitControls', LimitRows: 'LimitRows', LoadFailure: 'LoadFailure' },
  });

  // app/calls/[callId]/index.tsx처럼 전환은 매칭 화면 밖에 둔다
  function Host() {
    const { isActive } = session.useLive(async () => 'entry');
    const conversion = session.useConversion('call_1', { isActive, onChange: () => {}, onConverted: (id: string) => void opened.push(id) }, compare);
    return jsx(MatchingScreen, { callId: 'call_1', onChange: () => {}, conversion });
  }

  let nodes: Node[] = [];
  const settle = async () => {
    for (let i = 0; i < 5; i++) {
      nodes = draw({ type: Host, props: {} });
      await new Promise<void>((done) => { setImmediate(() => done()); });
    }
    nodes = draw({ type: Host, props: {} });
  };
  const all = (type: string) => nodes.filter((node) => node.type === type);
  const button = (title: string) => all('Button').find((node) => node.props.title === title);
  const usable = (title: string): Node => {
    const found = button(title);
    assert.ok(found && !found.props.disabled && !found.props.busy, `${title} 버튼을 누를 수 없다`);
    return found;
  };
  const rows = () => all('Rows').map((node) => Object.fromEntries(node.props.items) as Record<string, string>);
  return {
    world, answers, requests, opened, setApp, setFocus, settle, button, usable, rows,
    check: () => all('Check')[0],
    limits: () => all('LimitControls')[0],
    titles: () => all('Note').map((node) => node.props.title as string),
    failures: () => all('Failure').map((node) => node.props.children as string).filter(Boolean),
    quote: () => rows().find((one) => '이 금액의 유효 시간' in one),
    offers: () => rows().filter((one) => '예상 주행 시간' in one),
    count: (name: string) => requests.filter((one) => one.name === name).length,
    press: async (title: string) => {
      usable(title).props.onPress();
      await settle();
    },
    // 다시 그리기 전에 같은 버튼이 두 번 눌린다
    pressTwice: async (title: string) => {
      const { onPress } = usable(title).props;
      onPress();
      onPress();
      await settle();
    },
  };
}

type Screen = ReturnType<typeof open>;

async function ready(options: Parameters<typeof open>[0] = { isOpen: true }): Promise<Screen> {
  const screen = open(options);
  await screen.settle();
  return screen;
}

async function agreed(options?: Parameters<typeof open>[0]): Promise<Screen> {
  const screen = await ready(options);
  await screen.press(ASK);
  screen.check().props.onChange(true);
  await screen.settle();
  assert.equal(screen.check().props.checked, true);
  screen.usable(CHANGE);
  return screen;
}

test('운영 설정 그대로면 비교 버튼 없이 금액만 보이고, 동의하거나 보낼 곳이 없다', async () => {
  assert.equal(conversionLogic.CAN_SUBMIT, false);
  const screen = await ready({});
  assert.equal(screen.button(COMPARE), undefined);
  await screen.press(ASK);
  assert.deepEqual(screen.quote(), {
    '바꿀 방식': '혼자 타기', '인원': '1명', '경로': '일행 경로 없음', '호출 버전': '4', '예상 총 요금': '12,000원', '내 예상 부담': '12,000원',
    '상대를 기다리는 마감': deadlineText(WAIT), '이 금액의 기한': deadlineText('2026-12-29T10:01:00Z'), '이 금액의 유효 시간': '60초',
  });
  assert.ok(screen.titles().includes('지금은 예상 금액만 볼 수 있어요'));
  assert.deepEqual([screen.check(), screen.button(CHANGE), screen.count(CONVERT)], [undefined, undefined, 0]);
  await screen.press(CLOSE);
  assert.equal(screen.quote(), undefined);
  screen.usable(ASK);
});

test('비교, 선택, 동의, 제출을 버튼으로 잇고, 연달아 눌러도 한 번씩만 보낸다', async () => {
  const asked: unknown[] = [];
  const screen = await ready({ isOpen: true, compare: async (basis) => (asked.push(basis), comparison()) });
  await screen.pressTwice(COMPARE);
  assert.deepEqual(asked, [{ callId: 'call_1', version: 4, headcount: 1, target: 'SOLO', waitLimitAt: WAIT }]);
  const [current, option] = screen.offers();
  assert.deepEqual([current['지금 방식'], current['예상 주행 시간'], current['이 금액의 기한'], current['호출 버전']],
    ['동승으로 타기', '20분 0초', deadlineText('2026-12-29T10:00:40Z'), '4']);
  assert.deepEqual([option['바꿀 방식'], option['예상 주행 시간'], option['이 금액의 기한'], option['호출 버전']],
    ['혼자 타기', '15분 5초', deadlineText('2026-12-29T10:00:50Z'), '4']);
  assert.equal(screen.rows().at(-1)?.['이 비교의 유효 시간'], '40초', '가장 이른 기한까지만 고를 수 있다');

  await screen.pressTwice(PICK);
  assert.deepEqual([screen.count(ESTIMATE), screen.count(CONVERT), screen.offers().length], [1, 0, 0]);
  assert.equal(screen.button(CHANGE)?.props.disabled, true, '고른 것만으로는 보낼 수 없다');
  screen.check().props.onChange(true);
  await screen.settle();
  await screen.pressTwice(CHANGE);
  const [sent] = screen.requests.filter((one) => one.name === CONVERT);
  assert.deepEqual(JSON.parse(sent.body!), { target_mode: 'SOLO', confirmed_fare_estimate_krw: 12000, quote_id: `cq_${'a'.repeat(32)}` });
  assert.deepEqual([screen.count(CONVERT), screen.opened], [1, ['call_2']]);
});

test('동의를 철회하면 앞서 그린 버튼으로도 보내지 못한다', async () => {
  const screen = await agreed();
  const old = screen.usable(CHANGE);
  screen.check().props.onChange(false);
  old.props.onPress();
  await screen.settle();
  old.props.onPress();
  await screen.settle();
  assert.deepEqual([screen.check().props.checked, screen.button(CHANGE)?.props.disabled, screen.count(CONVERT)], [false, true, 0]);
});

test('일행 경로는 긴 ID 대신 짧은 부호와 버전으로 가린다', async () => {
  const plan = `rtp_${'7'.repeat(32)}`;
  const route = { headcount: 2, routePlanId: plan, routeVersion: 3 };
  const compare = async () => comparison({ current: { ...comparison().current, ...route }, options: [offer({ ...route, mode: 'PARTY_ONLY' })] });
  const screen = await ready({ isOpen: true, compare });
  screen.answers[DETAIL] = () => detail({ headcount: 2 });
  screen.answers[ESTIMATE.replace('SOLO', 'PARTY_ONLY')] = () =>
    estimate({ target_mode: 'PARTY_ONLY', route_plan_id: plan, route_version: 3, my_fare_estimate_krw: 7000 });
  await screen.press(COMPARE);
  assert.deepEqual(screen.offers().map((one) => one['경로']), [routeText(plan, 3), routeText(plan, 3)]);
  await screen.press('일행끼리만 타기 금액 확인');
  assert.equal(screen.quote()?.['경로'], routeText(plan, 3));
  assert.ok(!routeText(plan, 3).includes(plan));
  assert.ok(!screen.titles().includes(NOTICE.changed));
});

test('새로고침이나 저장을 시작하면 바로 버리고, 같은 순번으로 돌아와도 앞의 동의로 보내지 않는다', async () => {
  for (const title of [RELOAD, '조건 바꾸기']) {
    const screen = await agreed();
    if (title !== RELOAD) {
      screen.limits().props.onChange({ walk_limit_minutes: 3 });
      await screen.settle();
    }
    const old = screen.usable(CHANGE);
    screen.usable(title).props.onPress();
    old.props.onPress(); // 다시 그리기 전에 누른다
    await screen.settle();
    old.props.onPress();
    await screen.settle();
    assert.deepEqual([screen.count(CONVERT), screen.quote(), screen.count(SAVE)], [0, undefined, title === RELOAD ? 0 : 1], title);
    assert.ok(screen.titles().includes(NOTICE.reloaded), title);
    assert.equal(screen.count(MATCHING), 2, title);
    await screen.press(ASK);
    assert.equal(screen.check().props.checked, false, `${title}: 새 금액에는 다시 동의해야 한다`);
  }
});

test('다시 조회하는 동안 온 비교와 견적은 보여 주지 않는다', async () => {
  const slow = later<unknown>();
  const screen = await ready({ isOpen: true, compare: () => slow.answer });
  await screen.press(COMPARE);
  await screen.press(RELOAD);
  slow.done(comparison());
  await screen.settle();
  assert.deepEqual([screen.offers(), screen.quote()], [[], undefined]);
  screen.usable(COMPARE);

  const late = later<unknown>();
  screen.answers[ESTIMATE] = () => late.answer;
  await screen.press(ASK);
  await screen.press(RELOAD);
  late.done(estimate());
  await screen.settle();
  assert.equal(screen.quote(), undefined);
  screen.usable(ASK);
});

test('앱이 가려지거나 화면을 떠나면 버리고, 돌아오면 시각을 다시 맞춘다', async () => {
  for (const away of ['inactive', 'background', 'blur']) {
    const screen = await agreed();
    const old = screen.usable(CHANGE);
    if (away === 'blur') screen.setFocus(false);
    else screen.setApp(away);
    old.props.onPress();
    await screen.settle();
    assert.equal(screen.quote(), undefined, away);
    if (away === 'blur') screen.setFocus(true);
    else screen.setApp('active');
    await screen.settle();
    old.props.onPress();
    await screen.settle();
    assert.deepEqual([screen.quote(), screen.count(CONVERT), screen.world.resets], [undefined, 0, away === 'blur' ? 0 : 1], away);
    assert.ok(screen.titles().includes(NOTICE.left), away);
  }
});

test('앱이 가려진 사이 전환이 끝나면 옮기지 않고, 돌아왔을 때 한 번만 연다', async () => {
  for (const away of ['inactive', 'background']) {
    const slow = later<unknown>();
    const screen = await agreed();
    screen.answers[CONVERT] = () => slow.answer;
    await screen.press(CHANGE);
    screen.setApp(away);
    slow.done(receipt());
    await screen.settle();
    assert.deepEqual(screen.opened, [], away);
    screen.setApp('active');
    await screen.settle();
    screen.setApp(away);
    screen.setApp('active');
    screen.setFocus(false);
    screen.setFocus(true);
    await screen.settle();
    assert.deepEqual([screen.opened, screen.count(CONVERT)], [['call_2'], 1], away);
  }
});

test('금액이 올랐다는 답은 떠나지 않은 화면에서만 새 금액을 바로 조회한다', async () => {
  for (const isBack of [false, true]) {
    const slow = later<unknown>();
    const screen = await agreed();
    screen.answers[CONVERT] = () => slow.answer;
    await screen.press(CHANGE);
    if (isBack) {
      screen.setFocus(false);
      await screen.settle();
      screen.setFocus(true);
      await screen.settle();
    }
    slow.fail(new Refused(409, 'FARE_ESTIMATE_CHANGED'));
    await screen.settle();
    assert.deepEqual([screen.count(ESTIMATE), screen.quote() !== undefined], isBack ? [1, false] : [2, true]);
    assert.ok(screen.titles().includes(NOTICE.raised));
    if (!isBack) assert.equal(screen.check().props.checked, false);
  }
});

test('첫 전환이 401이면 토큰을 갱신하고, 그사이 화면이 그대로일 때만 다시 보낸다', async () => {
  const changes: [string, (screen: Screen) => void, boolean][] = [
    ['그대로', () => {}, true], ['새로고침', (screen) => screen.usable(RELOAD).props.onPress(), false], ['가려짐', (screen) => screen.setApp('inactive'), false],
    ['떠남', (screen) => screen.setFocus(false), false], ['만료', ({ world }) => { world.now = NOW + 60_000; }, false],
    ['시각 모름', ({ world }) => { world.now = null; }, false],
  ];
  for (const [name, change, isSent] of changes) {
    const renewed = later<unknown>();
    const screen = await agreed();
    let tries = 0;
    screen.answers[CONVERT] = () => {
      if (++tries === 1) throw new Refused(401, 'UNAUTHORIZED');
      return receipt();
    };
    screen.answers[TOKENS] = () => renewed.answer;
    await screen.press(CHANGE);
    assert.deepEqual([screen.count(TOKENS), screen.count(CONVERT)], [1, 1], name);
    change(screen);
    await screen.settle();
    renewed.done(tokensOf(2));
    await screen.settle();
    const sent = screen.requests.filter((one) => one.name === CONVERT);
    assert.deepEqual([sent.length, screen.opened], isSent ? [2, ['call_2']] : [1, []], name);
    if (isSent) assert.deepEqual(sent[1], sent[0], '같은 키와 본문이다');
    else assert.equal(screen.button(RECHECK), undefined, `${name}: 보내지 않은 것이 분명하다`);
  }
});

test('결과를 모르면 떠났다 돌아와도 처음 키와 본문으로만, 누를 때마다 한 번 다시 묻는다', async () => {
  const screen = await agreed();
  screen.answers[CONVERT] = () => { throw new Error('끊김'); };
  await screen.press(CHANGE);
  screen.setApp('background');
  screen.setApp('active');
  await screen.settle();
  assert.equal(screen.button(ASK), undefined, '결과를 알기 전에는 새로 묻지 않는다');
  await screen.pressTwice(RECHECK);
  assert.equal(screen.count(CONVERT), 2);
  screen.answers[CONVERT] = receipt;
  await screen.pressTwice(RECHECK);
  const sent = screen.requests.filter((one) => one.name === CONVERT);
  assert.equal(sent.length, 3);
  for (const one of sent) assert.deepEqual(one, sent[0]);
  assert.deepEqual(screen.opened, ['call_2']);
});

test('최초 대기 마감이 먼저면 그때까지만 보이고, 끝난 견적은 시계가 돌아와도 끝난 것이다', async () => {
  const soon = '2026-12-29T10:00:30Z';
  const screen = open({ isOpen: true });
  screen.answers[MATCHING] = () => matching({ wait_limit_at: soon });
  screen.answers[DETAIL] = () => detail({ wait_limit_at: soon });
  await screen.settle();
  await screen.press(ASK);
  assert.deepEqual([screen.quote()?.['이 금액의 유효 시간'], screen.quote()?.['이 금액의 기한']], ['30초', deadlineText(soon)]);
  screen.check().props.onChange(true);
  screen.world.now = NOW + 29_999;
  await screen.settle();
  const old = screen.usable(CHANGE);
  for (const now of [NOW + 30_000, NOW]) {
    screen.world.now = now;
    await screen.settle();
    old.props.onPress();
    await screen.settle();
    const { checked, disabled } = screen.check().props;
    assert.deepEqual([screen.quote()?.['이 금액의 유효 시간'], checked, disabled, screen.button(CHANGE)?.props.disabled], ['끝남', false, true, true]);
  }
  assert.equal(screen.count(CONVERT), 0);
  await screen.press(AGAIN);
  assert.equal(screen.quote()?.['이 금액의 유효 시간'], '30초');
});

test('취소되거나 배정됐거나 마감이 바뀐 호출이면 견적을 묻지 않는다', async () => {
  for (const change of [{ status: 'CANCELED' }, { trip_id: 'trip_1' }, { wait_limit_at: '2026-12-29T10:15:00Z' }]) {
    const screen = await ready();
    screen.answers[DETAIL] = () => detail(change);
    await screen.press(ASK);
    assert.deepEqual([screen.count(ESTIMATE), screen.quote(), screen.titles().includes(NOTICE.dropped)], [0, undefined, true], JSON.stringify(change));
  }
});

test('비교하지 못한 것과 바꿀 방식이 없는 것을 나눠 알리고, 없다는 답도 기한이 지나면 거둔다', async () => {
  const supplies = [async () => { throw new Refused(503); }, async () => comparison({ options: [] })];
  const screen = await ready({ isOpen: true, compare: () => supplies.shift()!() });
  await screen.press(COMPARE);
  assert.deepEqual(screen.failures(), ['호출 방식을 비교하지 못했어요. 안내']);
  screen.usable(ASK);
  await screen.press('다시 비교하기');
  assert.ok(screen.titles().includes('지금 바꿀 수 있는 방식이 없어요'));
  assert.deepEqual([screen.failures(), screen.offers().length, screen.button(PICK)], [[], 1, undefined]);
  screen.world.now = NOW + 40_000;
  await screen.settle();
  assert.deepEqual([screen.titles().includes('지금 바꿀 수 있는 방식이 없어요'), screen.titles().includes(NOTICE.expired)], [false, true]);
  screen.usable(COMPARE);
});

test('앞서 그린 닫기와, 아무것도 없던 화면의 버튼은 새 화면에 쓰지 않는다', async () => {
  let compared = 0;
  const screen = await ready({ isOpen: true, compare: async () => (compared++, comparison()) });
  const idle = [screen.usable(ASK), screen.usable(COMPARE)];
  await screen.press(RELOAD);
  for (const one of idle) one.props.onPress();
  await screen.settle();
  assert.deepEqual([screen.count(ESTIMATE), compared], [0, 0]);

  await screen.press(ASK);
  const close = screen.usable(CLOSE);
  screen.world.now = NOW + 60_000;
  await screen.settle();
  screen.world.now = NOW;
  await screen.press(AGAIN);
  close.props.onPress();
  await screen.settle();
  assert.equal(screen.quote()?.['이 금액의 유효 시간'], '60초', '새 견적을 닫지 않는다');
  await screen.press(CLOSE);
  assert.equal(screen.quote(), undefined);
});