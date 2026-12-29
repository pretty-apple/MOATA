import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createApi } from '../../../../packages/shared/src/api.ts';
import { createRecovery, decide, detailPath, type CallDetail, type Current } from './recovery.ts';

const CURRENT = '/customer/calls/current';
const PATH = '/customer/calls/call_1';
const PLACE = { name: '잠실', address: null, lat: 37.5, lng: 127 };

const detail = (over: object = {}) =>
  ({
    call_id: 'call_1', mode: 'EXTERNAL_POOL', status: 'REQUESTED', origin: PLACE, destination: PLACE, headcount: 1, requested_at: '2026-12-28T00:00:00Z',
    wait_limit_at: null, state_version: 0, condition: null, agreed_cap_krw: null, trip_id: null, end_reason: null, ...over,
  }) as CallDetail;
const current = (call: object = {}, over: object = {}) =>
  ({
    call: { call_id: 'call_1', mode: 'EXTERNAL_POOL', status: 'REQUESTED', state_version: 0, ...call },
    active_proposal: null, trip: null, pickup: null, my_ride: null, my_share: null, server_time: '2026-12-28T00:10:00Z', ...over,
  }) as unknown as Current;
const offer = (over: object = {}) => ({ active_proposal: { proposal_id: 'prop_1', status: 'REP_PENDING', expires_at: '2026-12-28T00:10:45Z', decision: null, ...over } });
const riding = (mine: string | null, trip = 'ASSIGNED', tripId = 'trip_1') => ({
  trip: { trip_id: tripId, status: trip }, my_ride: mine && { participant_id: 'ptc_1', status: mine },
});

const tick = () => new Promise<void>((done) => setImmediate(done));

function setup() {
  const waiting: { path: string; ok(data: unknown): Promise<void>; fail(status: number, code?: string): Promise<void> }[] = [];
  const sent: string[] = [];
  const clock = { at: 1000 };
  const recovery = createRecovery({
    now: () => clock.at,
    request: <T>(_method: 'GET', path: string) =>
      new Promise<T>((done, reject) => {
        sent.push(path);
        waiting.push({
          path,
          ok: (data) => (done(data as T), tick()),
          fail: (status, code = 'UNKNOWN') => (reject(Object.assign(new Error('안내'), { status, code })), tick()),
        });
      }),
  });
  recovery.setSession('a');
  const take = (path: string) => {
    const at = waiting.findIndex((w) => w.path === path);
    assert.ok(at >= 0, `${path} 요청이 없음`);
    return waiting.splice(at, 1)[0];
  };
  const view = () => recovery.getState().view;
  // 명시한 호출은 상세 다음에 current를 읽는다
  const show = async (call: object, rest: object = {}, trip: string | null = null) => {
    await take(PATH).ok(detail({ ...call, trip_id: trip }));
    await take(CURRENT).ok(current(call, rest));
  };
  return { recovery, sent, clock, take, view, show };
}

test('경로를 바꾸거나 current로 읽힐 수 있는 ID는 보내지 않는다', () => {
  assert.equal(detailPath('call_1'), PATH);
  assert.equal(detailPath('a?b#c%2e'), '/customer/calls/a%3Fb%23c%252e');
  for (const id of ['', ' ', 'current', '.', '..', '../me', 'call_1/matching', 'current/', 'a\\b', 'a\u0000', '\ud800']) assert.equal(detailPath(id), null, JSON.stringify(id));
  const { recovery, sent, view } = setup();
  recovery.open('current');
  assert.deepEqual(view(), { stage: 'INVALID' });
  assert.deepEqual(sent, []);
});

test('찾는 중에는 P18, 서버 시각으로 살아 있는 대표 제안이면 P08이다', () => {
  assert.deepEqual(decide(detail(), current()), { stage: 'SEARCHING', callId: 'call_1' });
  for (const status of ['REQUESTED', 'PROVISIONAL']) {
    assert.deepEqual(decide(detail({ status }), current({ status }, offer())),
      { stage: 'PROPOSAL', callId: 'call_1', proposalId: 'prop_1', expiresAt: '2026-12-28T00:10:45Z' });
  }
  for (const ended of [{ expires_at: '2026-12-28T00:10:00Z' }, { expires_at: '2026-12-28T00:09:59Z' }, { expires_at: 'x' }, { status: 'CLOSED' }, { status: 'DRIVER_PENDING' }]) {
    assert.equal(decide(detail(), current({}, offer(ended))).stage, 'SEARCHING', JSON.stringify(ended));
  }
});

test('임시 확보나 동의만으로 배정이 됐다고 보지 않는다', () => {
  const call = { status: 'PROVISIONAL' };
  assert.equal(decide(detail(call), current(call)).stage, 'WAITING');
  assert.equal(decide(detail(call), current(call, offer({ decision: 'ACCEPTED' }))).stage, 'PROPOSAL');
  assert.equal(decide(detail(call), current(call, offer({ decision: 'ACCEPTED', status: 'DRIVER_PENDING' }))).stage, 'WAITING');
  assert.equal(decide(detail({ ...call, trip_id: 'trip_1' }), current(call, riding('WAITING'))).stage, 'WAITING');
  assert.equal(decide(detail({ mode: 'SOLO' }), current({ mode: 'SOLO' })).stage, 'WAITING');
});

test('본인의 탑승 상태로 승차 대기, 탑승, 개인 종료를 가른다', () => {
  const stage = (status: string, mine: string | null, trip = 'ASSIGNED') => decide(detail({ status, trip_id: 'trip_1' }), current({ status }, riding(mine, trip))).stage;
  for (const mine of ['WAITING', 'CHECKED_IN', 'PIN_VERIFIED', 'RECHECK']) {
    assert.equal(stage('CONFIRMED', mine), 'PICKUP');
    assert.equal(stage('BOARDED', mine), 'PICKUP', '일행만 먼저 탔다');
    assert.equal(stage('BOARDED', mine, 'IN_PROGRESS'), 'RECHECK');
  }
  assert.equal(stage('BOARDED', 'BOARDED'), 'RIDING');
  assert.equal(stage('BOARDED', 'BOARDED', 'IN_PROGRESS'), 'RIDING');
  assert.equal(stage('CONFIRMED', 'BOARDED'), 'RECHECK');
  for (const mine of ['ALIGHTED', 'NO_SHOW']) assert.equal(stage('BOARDED', mine, 'IN_PROGRESS'), 'LEFT');
  for (const mine of [null, 'SOMETHING']) assert.equal(stage('BOARDED', mine), 'RECHECK');
  assert.equal(stage('BOARDED', 'BOARDED', 'COMPLETED'), 'RECHECK');
  assert.deepEqual(decide(detail({ status: 'CONFIRMED', trip_id: 'trip_1' }), current({ status: 'CONFIRMED' }, riding('WAITING'))),
    { stage: 'PICKUP', callId: 'call_1', tripId: 'trip_1' });
});

test('상세와 current가 어긋나면 다시 확인한다', () => {
  const call = { status: 'CONFIRMED', state_version: 3 };
  const mine = detail({ ...call, trip_id: 'trip_1' });
  const cases: [string, CallDetail, Current | null][] = [
    ['current 없음', mine, null],
    ['다른 호출', mine, current({ ...call, call_id: 'call_2' }, riding('WAITING'))],
    ['다른 상태', mine, current({ ...call, status: 'BOARDED' }, riding('WAITING'))],
    ['다른 버전', mine, current({ ...call, state_version: 4 }, riding('WAITING'))],
    ['다른 방식', mine, current({ ...call, mode: 'SOLO' }, riding('WAITING'))],
    ['끝난 호출의 다른 방식', detail({ status: 'CANCELED', state_version: 3 }), current({ ...call, mode: 'SOLO' })],
    ['다른 운행', mine, current(call, riding('WAITING', 'ASSIGNED', 'trip_2'))],
    ['상세에 운행 없음', detail(call), current(call, riding('WAITING'))],
    ['current에 운행 없음', mine, current(call)],
    ['모르는 상태', detail({ status: 'NEW' }), current({ status: 'NEW' })],
  ];
  for (const [name, a, b] of cases) assert.deepEqual(decide(a, b), { stage: 'RECHECK', callId: 'call_1' }, name);
});

test('끝난 호출은 current를 부르지 않고 종료로 보인다', async () => {
  for (const status of ['COMPLETED', 'CANCELED', 'UNMATCHED', 'NO_SHOW']) {
    const { recovery, sent, take, view } = setup();
    recovery.open('call_1');
    await take(PATH).ok(detail({ status, end_reason: 'WHY' }));
    assert.deepEqual(view(), { stage: 'ENDED', callId: 'call_1', status, reason: 'WHY' });
    assert.deepEqual(sent, [PATH]);
  }
  const ended = detail({ status: 'CANCELED', state_version: 5 });
  assert.equal(decide(ended, current({ status: 'CONFIRMED', state_version: 4 })).stage, 'ENDED');
  assert.equal(decide(ended, current({ status: 'CONFIRMED', state_version: 6 })).stage, 'RECHECK');
});

test('명시한 호출을 다른 current로 바꾸지 않는다', async () => {
  const { recovery, take, view } = setup();
  recovery.open('call_1');
  await take(PATH).ok(detail());
  await take(CURRENT).ok(current({ call_id: 'call_2' }));
  assert.deepEqual(view(), { stage: 'RECHECK', callId: 'call_1' });
  assert.equal(recovery.getState().detail, null);
  recovery.refresh();
  await take(PATH).ok(detail({ call_id: 'call_2' }));
  assert.deepEqual(recovery.getState(), { view: { stage: 'RECHECK', callId: 'call_1' }, detail: null, isLoading: false });
});

test('자동 복원은 최신 current를 따르고, null이면 진행 중인 호출이 없다', async () => {
  const { recovery, sent, take, view } = setup();
  recovery.restore();
  await take(CURRENT).ok(current());
  await take(PATH).ok(detail());
  assert.deepEqual(view(), { stage: 'SEARCHING', callId: 'call_1' });
  assert.equal(recovery.getState().detail?.call_id, 'call_1');
  recovery.refresh();
  await take(CURRENT).ok(null);
  assert.deepEqual(recovery.getState(), { view: { stage: 'NONE' }, detail: null, isLoading: false });
  assert.deepEqual(sent, [CURRENT, PATH, CURRENT]);
});

test('같은 조회는 합치고, 다시 연결하면 새로 조회한다', async () => {
  const { recovery, sent, take, view, show } = setup();
  const first = recovery.open('call_1');
  assert.equal(recovery.open('call_1'), first);
  assert.deepEqual(sent, [PATH]);
  const old = take(PATH);
  recovery.refresh();
  assert.deepEqual(sent, [PATH, PATH]);
  await old.ok(detail({ status: 'CANCELED' }));
  assert.equal(view().stage, 'LOADING');
  await show({});
  assert.equal(view().stage, 'SEARCHING');
  recovery.open('call_1');
  assert.equal(recovery.getState().isLoading, true);
  assert.equal(view().stage, 'SEARCHING', '다시 읽는 동안 화면을 비우지 않는다');
  assert.equal(sent.at(-1), PATH);
});

test('끝났다는 알림을 받고 바로 다시 열면 끝난 요청에 합치지 않는다', async () => {
  const { recovery, sent, take } = setup();
  recovery.open('call_1');
  const stop = recovery.subscribe(() => {
    if (recovery.getState().view.stage !== 'ENDED') return;
    stop();
    recovery.open('call_1');
  });
  await take(PATH).ok(detail({ status: 'CANCELED' }));
  assert.deepEqual(sent, [PATH, PATH]);
});

test('A→B→A로 옮긴 뒤 늦게 온 앞선 답은 모두 버린다', async () => {
  const late: [string, (w: ReturnType<ReturnType<typeof setup>['take']>) => Promise<void>][] = [
    ['성공', (w) => w.ok(detail({ status: 'CANCELED', state_version: 9 }))],
    ['통신 실패', (w) => w.fail(0, 'NETWORK')],
    ['권한 오류', (w) => w.fail(403, 'NOT_CALL_MEMBER')],
    ['null', (w) => w.ok(null)],
  ];
  for (const [name, answer] of late) {
    const { recovery, take, view, show } = setup();
    recovery.open('call_1');
    const a = take(PATH);
    recovery.open('call_2');
    const b = take('/customer/calls/call_2');
    recovery.open('call_1');
    await answer(a);
    await answer(b);
    assert.deepEqual(view(), { stage: 'LOADING', callId: 'call_1' }, name);
    await show({ state_version: 1 });
    assert.deepEqual(view(), { stage: 'SEARCHING', callId: 'call_1' }, name);
  }
});

test('늦게 온 앞선 current의 null과 오류는 새 화면을 지우지 않는다', async () => {
  for (const answer of ['null', 'error']) {
    const { recovery, take, view, show } = setup();
    recovery.restore();
    const old = take(CURRENT);
    recovery.open('call_1');
    await show({});
    await (answer === 'null' ? old.ok(null) : old.fail(500));
    assert.deepEqual(view(), { stage: 'SEARCHING', callId: 'call_1' });
  }
});

test('상세를 읽은 뒤에 대상이 바뀌면 이어지는 current를 부르지 않는다', async () => {
  const { recovery, sent, take, view } = setup();
  recovery.open('call_1');
  const old = take(PATH);
  recovery.open('call_2');
  await old.ok(detail());
  assert.deepEqual(sent, [PATH, '/customer/calls/call_2']);
  assert.deepEqual(view(), { stage: 'LOADING', callId: 'call_2' });
});

test('계정을 A→B→A로 바꾸면 앞선 답과 번호를 모두 버린다', async () => {
  for (const answer of ['ok', 'fail', 'null']) {
    const { recovery, sent, take, view, show } = setup();
    recovery.open('call_1');
    await show({ state_version: 8 });
    recovery.refresh();
    const old = take(PATH);
    recovery.setSession('b');
    assert.deepEqual(recovery.getState(), { view: { stage: 'IDLE' }, detail: null, isLoading: false });
    recovery.setSession('a');
    await (answer === 'ok' ? old.ok(detail({ status: 'CANCELED', state_version: 9 })) : answer === 'null' ? old.ok(null) : old.fail(403));
    assert.deepEqual(view(), { stage: 'IDLE' });
    recovery.refresh();
    assert.equal(sent.length, 3, '앞 계정이 보던 호출을 다시 읽지 않는다');
    recovery.open('call_1');
    await show({ state_version: 1 });
    assert.equal(view().stage, 'SEARCHING');
  }
});

test('로그아웃하면 비우고 조회하지 않는다. 같은 로그인을 다시 알리면 그대로 둔다', async () => {
  const { recovery, sent, view, show } = setup();
  recovery.open('call_1');
  await show({});
  recovery.setSession('a');
  assert.equal(view().stage, 'SEARCHING');
  recovery.setSession(null);
  await Promise.all([recovery.open('call_1'), recovery.restore(), recovery.refresh()]);
  assert.deepEqual(recovery.getState(), { view: { stage: 'IDLE' }, detail: null, isLoading: false });
  assert.equal(sent.length, 2);
});

test('본 것보다 낮은 번호의 답은 화면을 되돌리지 않는다 (0→2→1)', async () => {
  const { recovery, view, show } = setup();
  recovery.open('call_1');
  await show({ state_version: 0 });
  assert.equal(view().stage, 'SEARCHING');
  recovery.refresh();
  await show({ status: 'CONFIRMED', state_version: 2 }, riding('WAITING'), 'trip_1');
  assert.equal(view().stage, 'PICKUP');
  recovery.refresh();
  await show({ state_version: 1 });
  assert.equal(view().stage, 'PICKUP');
  assert.equal(recovery.getState().detail?.state_version, 2);
  assert.equal(recovery.getState().isLoading, false);
});

test('통신에 실패해도 본 번호를 잊지 않는다 (2→실패→1)', async () => {
  const { recovery, take, view, show } = setup();
  recovery.open('call_1');
  await show({ state_version: 2 });
  recovery.refresh();
  await take(PATH).fail(0, 'NETWORK');
  recovery.refresh();
  await show({ state_version: 1 });
  assert.equal(view().stage, 'FAILED');
  recovery.open('call_2');
  recovery.open('call_1');
  await show({ state_version: 1 });
  assert.deepEqual(view(), { stage: 'RECHECK', callId: 'call_1' });
  recovery.refresh();
  await show({ state_version: 2 });
  assert.equal(view().stage, 'SEARCHING');
});

test('상세를 받은 뒤 current가 실패하거나 비거나 잘못돼도 받은 번호를 잊지 않는다', async () => {
  const answers: [string, (w: ReturnType<ReturnType<typeof setup>['take']>) => Promise<void>][] = [
    ['FAILED', (w) => w.fail(0, 'NETWORK')],
    ['RECHECK', (w) => w.ok(null)],
    ['RECHECK', (w) => w.ok(current({ state_version: -1 }))],
  ];
  for (const [stage, answer] of answers) {
    const { recovery, take, view, show } = setup();
    recovery.open('call_1');
    await take(PATH).ok(detail({ state_version: 2 }));
    await answer(take(CURRENT));
    assert.equal(view().stage, stage);
    recovery.refresh();
    await show({ state_version: 1 });
    assert.equal(view().stage, stage);
    recovery.refresh();
    await show({ state_version: 2 });
    assert.equal(view().stage, 'SEARCHING');
  }
});

test('자동 복원에서 current를 받은 뒤 상세가 실패해도 받은 번호를 잊지 않는다', async () => {
  const { recovery, take, view } = setup();
  recovery.restore();
  await take(CURRENT).ok(current({ state_version: 2 }));
  await take(PATH).fail(0, 'NETWORK');
  for (const [version, stage] of [[1, 'FAILED'], [2, 'SEARCHING']] as const) {
    recovery.refresh();
    await take(CURRENT).ok(current({ state_version: version }));
    await take(PATH).ok(detail({ state_version: version }));
    assert.equal(view().stage, stage);
  }
});

test('한쪽만 새 번호여도 다시 확인하고, 그보다 낮은 답으로 돌아가지 않는다 (2→3·1→2)', async () => {
  for (const [first, second] of [[3, 1], [1, 3]]) {
    const { recovery, take, view, show } = setup();
    recovery.open('call_1');
    await show({ state_version: 2 });
    assert.equal(view().stage, 'SEARCHING');
    recovery.refresh();
    await take(PATH).ok(detail({ state_version: first }));
    await take(CURRENT).ok(current({ state_version: second }));
    assert.deepEqual(view(), { stage: 'RECHECK', callId: 'call_1' });
    recovery.refresh();
    await show({ state_version: 2 });
    assert.deepEqual(view(), { stage: 'RECHECK', callId: 'call_1' });
    recovery.refresh();
    await show({ state_version: 3 });
    assert.equal(view().stage, 'SEARCHING');
  }
});

test('한쪽만 낮거나 두 답이 어긋나면 보던 제안을 지키지 않는다', async () => {
  const cases: [string, object, Current | null][] = [
    ['상세만 낮고 제안 없음', { state_version: 1 }, current({ state_version: 2 })],
    ['상세만 낮고 제안 만료', { state_version: 1 }, current({ state_version: 2 }, offer({ expires_at: '2026-12-28T00:09:59Z' }))],
    ['current만 낮음', { state_version: 2 }, current({ state_version: 1 }, offer())],
    ['둘 다 낮고 방식이 다름', { state_version: 1 }, current({ state_version: 1, mode: 'SOLO' }, offer())],
    ['둘 다 낮고 상태가 다름', { state_version: 1 }, current({ state_version: 1, status: 'PROVISIONAL' }, offer())],
    ['둘 다 낮고 번호도 다름', { state_version: 0 }, current({ state_version: 1 }, offer())],
    ['current 없음', { state_version: 1 }, null],
    ['다른 호출', { state_version: 1 }, current({ call_id: 'call_2', state_version: 1 })],
    ['둘 다 낮지만 보던 제안의 시간이 지남', { state_version: 1 }, current({ state_version: 1 }, { server_time: '2026-12-28T00:10:45Z' })],
  ];
  for (const [name, nextDetail, nextCurrent] of cases) {
    const { recovery, take, view, show } = setup();
    recovery.open('call_1');
    await show({ state_version: 2 }, offer());
    assert.equal(view().stage, 'PROPOSAL', name);
    recovery.refresh();
    await take(PATH).ok(detail(nextDetail));
    await take(CURRENT).ok(nextCurrent);
    assert.deepEqual(recovery.getState(), { view: { stage: 'RECHECK', callId: 'call_1' }, detail: null, isLoading: false }, name);
  }
});

test('한쪽만 낮거나 내 탑승이 빠지면 보던 탑승을 지키지 않는다', async () => {
  const call = { status: 'BOARDED', state_version: 1 };
  const cases: [string, Current][] = [
    ['상세만 낮고 내 탑승 없음', current({ ...call, state_version: 2 }, riding(null))],
    ['둘 다 낮고 내 탑승 없음', current(call, riding(null))],
    ['둘 다 낮은데 이미 내림', current(call, riding('ALIGHTED', 'IN_PROGRESS'))],
  ];
  for (const [name, next] of cases) {
    const { recovery, take, view, show } = setup();
    recovery.open('call_1');
    await show({ ...call, state_version: 2 }, riding('BOARDED'), 'trip_1');
    assert.equal(view().stage, 'RIDING', name);
    recovery.refresh();
    await take(PATH).ok(detail({ ...call, trip_id: 'trip_1' }));
    await take(CURRENT).ok(next);
    assert.deepEqual(recovery.getState(), { view: { stage: 'RECHECK', callId: 'call_1' }, detail: null, isLoading: false }, name);
  }
});

test('진행 중인 화면에 더 낮은 번호의 종료가 오면 다시 확인하고, 이미 끝난 화면은 지킨다', async () => {
  const { recovery, take, view, show } = setup();
  recovery.open('call_1');
  await show({ state_version: 2 });
  recovery.refresh();
  await take(PATH).ok(detail({ status: 'CANCELED', state_version: 1 }));
  assert.deepEqual(view(), { stage: 'RECHECK', callId: 'call_1' });
  recovery.refresh();
  await take(PATH).ok(detail({ status: 'CANCELED', state_version: 3 }));
  assert.equal(view().stage, 'ENDED');
  recovery.refresh();
  await show({ state_version: 2 });
  assert.equal(view().stage, 'ENDED');
});

test('두 답이 서로 맞고 함께 낮으면 아직 유효한 제안을 지킨다', async () => {
  const { recovery, view, show } = setup();
  recovery.open('call_1');
  await show({ state_version: 2 }, offer());
  recovery.refresh();
  await show({ state_version: 1 });
  assert.equal(view().stage, 'PROPOSAL');
  assert.equal(recovery.getState().detail?.state_version, 2);
  assert.equal(recovery.getState().isLoading, false);
});

test('더 높은 번호를 본 뒤 조회가 교체되면 보던 옛 화면을 이어 쓰지 않는다 (1→2 일부→1)', async () => {
  for (const mode of ['open', 'restore']) {
    const { recovery, take, view } = setup();
    const order = mode === 'open' ? [PATH, CURRENT] : [CURRENT, PATH];
    const answer = (path: string, version: number) =>
      take(path).ok(path === PATH ? detail({ state_version: version }) : current({ state_version: version }, offer()));
    const both = async (version: number) => {
      for (const path of order) await answer(path, version);
    };
    if (mode === 'open') recovery.open('call_1');
    else recovery.restore();
    await both(1);
    assert.equal(view().stage, 'PROPOSAL', mode);
    recovery.refresh();
    await answer(order[0], 2);
    const late = take(order[1]);
    recovery.refresh();
    await both(1);
    assert.deepEqual(recovery.getState(), { view: { stage: 'RECHECK', callId: 'call_1' }, detail: null, isLoading: false }, mode);
    await late.fail(0, 'NETWORK');
    assert.equal(view().stage, 'RECHECK', mode);
    recovery.refresh();
    await both(2);
    assert.equal(view().stage, 'PROPOSAL', mode);
  }
});

test('자동 복원은 상세를 기다린 시간까지 합쳐 제안 마감 정각부터 재확인한다', async (t) => {
  let elapsed = 0;
  t.mock.method(performance, 'now', () => elapsed);
  for (const delay of [999, 1000, 1300]) {
    const { recovery, sent, clock, take, view } = setup();
    const pending = current({}, { ...offer(), server_time: '2026-12-28T00:10:44Z' });
    recovery.restore();
    await take(CURRENT).ok(pending);
    elapsed += delay;
    clock.at += delay === 999 ? 86400000 : -86400000; // 단말 시각 변경은 경과 시간과 무관하다
    await take(PATH).ok(detail());
    assert.deepEqual(sent, [CURRENT, PATH]);
    if (delay < 1000) {
      assert.equal(view().stage, 'PROPOSAL');
      continue;
    }
    assert.deepEqual(recovery.getState(), { view: { stage: 'RECHECK', callId: 'call_1' }, detail: null, isLoading: false });
    recovery.refresh();
    await take(CURRENT).ok(current({}, offer()));
    await take(PATH).ok(detail());
    assert.equal(view().stage, 'SEARCHING', '과거 서버 시각으로 만료된 제안을 다시 열지 않는다');
  }
});

test('명시한 호출의 상세가 바뀌면 current를 기다리는 동안 이전 제안과 상세를 지우고 알린다', async () => {
  const { recovery, take, view, show } = setup();
  recovery.open('call_1');
  await show({ state_version: 2 }, offer());
  assert.equal(view().stage, 'PROPOSAL');
  recovery.refresh();
  const seen: string[] = [];
  recovery.subscribe(() => seen.push(view().stage));
  await take(PATH).ok(detail({ state_version: 3 }));
  assert.deepEqual(recovery.getState(), { view: { stage: 'LOADING', callId: 'call_1' }, detail: null, isLoading: true });
  assert.deepEqual(seen, ['LOADING']);
  await take(CURRENT).ok(current({ state_version: 3 }));
  assert.equal(view().stage, 'SEARCHING');
  assert.equal(recovery.getState().detail?.state_version, 3);
});

test('명시한 호출의 상세 변경 알림에서 로그아웃하거나 새로고침하면 이전 current를 요청하지 않는다', async () => {
  for (const logout of [true, false]) {
    const { recovery, sent, take, show, view } = setup();
    recovery.open('call_1');
    await show({ state_version: 2 }, offer());
    recovery.refresh();
    const stop = recovery.subscribe(() => {
      if (view().stage !== 'LOADING') return;
      stop();
      if (logout) recovery.setSession(null);
      else recovery.refresh();
    });
    await take(PATH).ok(detail({ status: 'PROVISIONAL', state_version: 2 }));
    assert.deepEqual(sent, logout ? [PATH, CURRENT, PATH] : [PATH, CURRENT, PATH, PATH]);
    if (!logout) await take(PATH).ok(detail({ status: 'CANCELED', state_version: 3 }));
    assert.equal(view().stage, logout ? 'IDLE' : 'ENDED');
  }
});

test('자동 복원의 current가 보던 화면을 무효로 하면 바로 지우고, 조회가 교체돼도 되살리지 않는다', async () => {
  const boarded = { status: 'BOARDED', state_version: 2 };
  const requested = { status: 'REQUESTED', state_version: 2 };
  const cases: [string, typeof boarded, object, string | null, Current][] = [
    ['내림', boarded, riding('BOARDED'), 'trip_1', current(boarded, riding('ALIGHTED', 'IN_PROGRESS'))],
    ['내 탑승 없음', boarded, riding('BOARDED'), 'trip_1', current(boarded, riding(null))],
    ['운행 교체', boarded, riding('BOARDED'), 'trip_1', current(boarded, riding('BOARDED', 'ASSIGNED', 'trip_2'))],
    ['제안 만료', requested, offer(), null, current(requested, { ...offer(), server_time: '2026-12-28T00:10:45Z' })],
    ['제안 없음', requested, offer(), null, current(requested)],
    ['제안 교체', requested, offer(), null, current(requested, offer({ proposal_id: 'prop_2' }))],
    ['다른 호출', boarded, riding('BOARDED'), 'trip_1', current({ call_id: 'call_2' })],
  ];
  for (const [name, call, rest, trip, next] of cases) {
    const { recovery, take, view } = setup();
    const both = async (version: number) => {
      await take(CURRENT).ok(current({ ...call, state_version: version }, rest));
      await take(PATH).ok(detail({ ...call, state_version: version, trip_id: trip }));
    };
    recovery.restore();
    await both(2);
    assert.equal(view().stage, trip ? 'RIDING' : 'PROPOSAL', name);
    recovery.refresh();
    await take(CURRENT).ok(next);
    assert.deepEqual(recovery.getState(), { view: { stage: 'LOADING', callId: null }, detail: null, isLoading: true }, name);
    const late = take(`/customer/calls/${next.call.call_id}`);
    recovery.refresh();
    await both(1);
    const recheck = { view: { stage: 'RECHECK', callId: 'call_1' }, detail: null, isLoading: false };
    assert.deepEqual(recovery.getState(), recheck, name);
    await late.ok(detail({ ...next.call, trip_id: trip }));
    assert.deepEqual(recovery.getState(), recheck, `${name}: 늦은 상세`);
  }
});

test('자동 복원의 current가 보던 화면과 맞거나 옛 답이면 화면을 지우지 않는다 (0→2→1)', async () => {
  const { recovery, take, view } = setup();
  const confirmed = { status: 'CONFIRMED', state_version: 2 };
  recovery.restore();
  await take(CURRENT).ok(current());
  await take(PATH).ok(detail());
  recovery.refresh();
  await take(CURRENT).ok(current());
  assert.equal(view().stage, 'SEARCHING');
  assert.equal(recovery.getState().isLoading, true);
  await take(PATH).ok(detail());
  recovery.refresh();
  await take(CURRENT).ok(current(confirmed, riding('WAITING')));
  assert.equal(view().stage, 'LOADING');
  await take(PATH).ok(detail({ ...confirmed, trip_id: 'trip_1' }));
  assert.equal(view().stage, 'PICKUP');
  recovery.refresh();
  await take(CURRENT).ok(current({ state_version: 1 }));
  assert.equal(view().stage, 'PICKUP');
  await take(PATH).ok(detail({ state_version: 1 }));
  assert.equal(view().stage, 'PICKUP');
  assert.equal(recovery.getState().detail?.state_version, 2);
  assert.equal(recovery.getState().isLoading, false);
});

test('화면을 지웠다는 알림 안에서 다시 불러도 조회를 겹치거나 앞선 조회를 잇지 않는다', async () => {
  const actions: [string, (recovery: ReturnType<typeof setup>['recovery']) => unknown, string[]][] = [
    ['같은 조회', (recovery) => recovery.restore(), [PATH]],
    ['새 조회', (recovery) => recovery.refresh(), [CURRENT]],
    ['로그아웃', (recovery) => recovery.setSession(null), []],
  ];
  for (const [name, act, next] of actions) {
    const { recovery, sent, take, view } = setup();
    recovery.restore();
    await take(CURRENT).ok(current({}, offer()));
    await take(PATH).ok(detail());
    recovery.refresh();
    const stop = recovery.subscribe(() => {
      if (view().stage !== 'LOADING') return;
      stop();
      act(recovery);
    });
    await take(CURRENT).ok(current());
    assert.deepEqual(sent, [CURRENT, PATH, CURRENT, ...next], name);
  }
});

test('번호가 낮은 current라도 제안이 만료됐다고 알리면 바로 지우고, 과거 시각의 답으로 되살리지 않는다', async () => {
  for (const at of ['2026-12-28T00:10:45Z', '2026-12-28T00:10:46Z']) {
    const { recovery, take, view, show } = setup();
    const both = async (version: number) => {
      await take(CURRENT).ok(current({ state_version: version }, offer()));
      await take(PATH).ok(detail({ state_version: version }));
    };
    recovery.restore();
    await both(2);
    assert.equal(view().stage, 'PROPOSAL', at);
    recovery.refresh();
    await take(CURRENT).ok(current({ state_version: 1 }, { ...offer(), server_time: at }));
    assert.deepEqual(recovery.getState(), { view: { stage: 'LOADING', callId: null }, detail: null, isLoading: true }, at);
    const late = take(PATH);
    recovery.refresh();
    await both(1);
    const recheck = { view: { stage: 'RECHECK', callId: 'call_1' }, detail: null, isLoading: false };
    assert.deepEqual(recovery.getState(), recheck, at);
    await late.ok(detail({ state_version: 2 }));
    assert.deepEqual(recovery.getState(), recheck, `${at}: 늦은 상세`);
    for (const version of [2, 1]) {
      recovery.refresh();
      await both(version);
      assert.equal(view().stage, 'SEARCHING', `${at}: 과거 시각의 ${version}`);
      assert.equal(recovery.getState().detail?.state_version, 2);
    }
    recovery.open('call_1');
    await show({ state_version: 2 }, offer());
    assert.equal(view().stage, 'SEARCHING', `${at}: 명시해 열어도 만료를 기억한다`);
    recovery.refresh();
    await show({ state_version: 2 }, offer({ proposal_id: 'prop_2', expires_at: '2026-12-28T00:11:30Z' }));
    assert.deepEqual(view(), { stage: 'PROPOSAL', callId: 'call_1', proposalId: 'prop_2', expiresAt: '2026-12-28T00:11:30Z' }, `${at}: 새 제안`);
    recovery.setSession('b');
    recovery.open('call_1');
    await show({ state_version: 2 }, offer());
    assert.equal(view().stage, 'PROPOSAL', `${at}: 앞 계정의 시각은 쓰지 않는다`);
  }
});

test('명시해 연 호출에서 본 서버 시각도 제안 만료 판단에 남긴다', async () => {
  const expired = { ...offer(), server_time: '2026-12-28T00:10:45Z' };
  for (const seenFrom of ['call_1', 'call_2']) {
    const { recovery, take, view, show } = setup();
    recovery.open('call_1');
    await show({ state_version: 2 }, offer());
    assert.equal(view().stage, 'PROPOSAL', seenFrom);
    if (seenFrom === 'call_1') recovery.refresh();
    else recovery.open('call_2');
    await take(`/customer/calls/${seenFrom}`).ok(detail({ call_id: seenFrom, state_version: 1 }));
    await take(CURRENT).ok(current({ state_version: 1 }, expired));
    assert.deepEqual(view(), { stage: 'RECHECK', callId: seenFrom });
    recovery.open('call_1');
    await show({ state_version: 2 }, offer());
    assert.equal(view().stage, 'SEARCHING', seenFrom);
  }
});

test('만료 전이거나 비정상이거나 늦게 온 서버 시각으로는 제안을 만료시키지 않는다', async () => {
  const { recovery, take, view } = setup();
  const answer = async (version: number, over: object = {}) => {
    await take(CURRENT).ok(current({ state_version: version }, { ...offer(), ...over }));
    assert.equal(view().stage === 'LOADING', false, '상세를 기다리는 동안 지우지 않는다');
    await take(PATH).ok(detail({ state_version: version }));
  };
  recovery.restore();
  await take(CURRENT).ok(current({ state_version: 2 }, offer()));
  await take(PATH).ok(detail({ state_version: 2 }));
  assert.equal(view().stage, 'PROPOSAL');
  recovery.refresh();
  await answer(1, { server_time: '2026-12-28T00:10:44Z' });
  assert.equal(view().stage, 'PROPOSAL', '만료 1초 전');
  assert.equal(recovery.getState().detail?.state_version, 2);
  for (const wrong of ['x', '', null, undefined, 9999]) {
    recovery.refresh();
    await answer(1, { server_time: wrong });
    assert.equal(view().stage, 'RECHECK', `${wrong}: 시각을 모르면 다시 확인한다`);
    recovery.refresh();
    await answer(2);
    assert.equal(view().stage, 'PROPOSAL', `${wrong}: 비정상 시각은 기억하지 않는다`);
  }
  recovery.refresh();
  const late = take(CURRENT);
  recovery.refresh();
  await late.ok(current({ state_version: 2 }, { server_time: '2026-12-28T00:10:46Z' }));
  assert.equal(view().stage, 'PROPOSAL', '교체된 조회의 답');
  await answer(2);
  assert.equal(view().stage, 'PROPOSAL', '교체된 조회의 시각은 기억하지 않는다');
});

test('실패 화면의 호출이 더는 진행 중이 아니면 바로 지우고, 옛 답으로 되살리지 않는다', async () => {
  const boarded = { status: 'BOARDED', state_version: 2 };
  const cases: [string, Current, string | null][] = [
    ...['ALIGHTED', 'NO_SHOW'].flatMap((mine) =>
      [2, 3].map((version): [string, Current, null] => [`${mine} ${version}`, current({ ...boarded, state_version: version }, riding(mine, 'IN_PROGRESS')), null])),
    ['다른 호출', current({ call_id: 'call_2' }), 'call_2'],
  ];
  for (const [name, next, activeId] of cases) {
    const { recovery, clock, take, view } = setup();
    const both = async (version: number) => {
      await take(CURRENT).ok(current({ ...boarded, state_version: version }, riding('BOARDED')));
      await take(PATH).ok(detail({ ...boarded, state_version: version, trip_id: 'trip_1' }));
    };
    clock.at = 100;
    recovery.restore();
    await both(2);
    assert.equal(view().stage, 'RIDING', name);
    clock.at = 9000;
    recovery.refresh();
    await take(CURRENT).fail(0, 'NETWORK');
    assert.deepEqual(view(), { stage: 'FAILED', callId: 'call_1', checkedAt: 100 }, name);
    recovery.refresh();
    await take(CURRENT).ok(next);
    assert.deepEqual(recovery.getState(), { view: { stage: 'LOADING', callId: null }, detail: null, isLoading: true }, name);
    const late = take(`/customer/calls/${next.call.call_id}`);
    recovery.refresh();
    await both(1);
    const recheck = { view: { stage: 'RECHECK', callId: 'call_1' }, detail: null, isLoading: false };
    assert.deepEqual(recovery.getState(), recheck, name);
    await late.fail(0, 'NETWORK');
    assert.deepEqual(recovery.getState(), recheck, `${name}: 늦은 상세`);
    recovery.refresh();
    await take(CURRENT).fail(0, 'NETWORK');
    assert.deepEqual(view(), { stage: 'FAILED', callId: activeId, checkedAt: null }, name);
  }
});

test('실패 화면에 남긴 ID가 새 current의 호출과 다르면 ID가 없었더라도 바로 지우고 알린다', async () => {
  for (const [before, isKept] of [[null, false], ['call_1', false], ['call_2', true]] as const) {
    const { recovery, clock, take, view } = setup();
    const name = `${before}→call_2`;
    const next = detail({ call_id: 'call_2' });
    const failed = { stage: 'FAILED', callId: before, checkedAt: 1200 };
    clock.at = 1200;
    recovery.restore();
    await take(CURRENT).ok(before && current({ call_id: before }));
    if (before) await take(`/customer/calls/${before}`).ok(detail({ call_id: before }));
    recovery.refresh();
    await take(CURRENT).fail(0, 'NETWORK');
    assert.deepEqual(view(), failed, name);
    recovery.refresh();
    const seen: string[] = [];
    recovery.subscribe(() => seen.push(view().stage));
    await take(CURRENT).ok(current({ call_id: 'call_2' }));
    assert.deepEqual(recovery.getState(), { view: isKept ? failed : { stage: 'LOADING', callId: null }, detail: null, isLoading: true }, name);
    assert.deepEqual(seen, isKept ? [] : ['LOADING'], name);
    await take('/customer/calls/call_2').ok(next);
    assert.deepEqual(recovery.getState(), { view: { stage: 'SEARCHING', callId: 'call_2' }, detail: next, isLoading: false }, name);
  }
});

test('아직 진행 중이거나 명시해 연 호출의 실패 화면은 옛 답이 와도 지킨다', async () => {
  const boarded = { status: 'BOARDED', state_version: 2 };
  for (const mode of ['restore', 'open']) {
    const { recovery, clock, take, view } = setup();
    const order = mode === 'open' ? [PATH, CURRENT] : [CURRENT, PATH];
    const answer = (path: string, version: number) => {
      const call = { ...boarded, state_version: version };
      return take(path).ok(path === PATH ? detail({ ...call, trip_id: 'trip_1' }) : current(call, riding('BOARDED')));
    };
    const failed = { stage: 'FAILED', callId: 'call_1', checkedAt: 100 };
    clock.at = 100;
    if (mode === 'open') recovery.open('call_1');
    else recovery.restore();
    for (const path of order) await answer(path, 2);
    assert.equal(view().stage, 'RIDING', mode);
    clock.at = 9000;
    recovery.refresh();
    await take(order[0]).fail(0, 'NETWORK');
    assert.deepEqual(view(), failed, mode);
    recovery.refresh();
    await answer(order[0], 2);
    assert.deepEqual(view(), failed, `${mode}: 이어지는 답을 기다리는 중`);
    take(order[1]); // 답이 오지 않은 채 교체된다
    recovery.refresh();
    for (const path of order) await answer(path, 1);
    assert.deepEqual(recovery.getState(), { view: failed, detail: null, isLoading: false }, mode);
  }
});

test('만료된 제안이나 실패 화면을 지웠다는 알림 안에서 다시 조회해도 앞선 조회를 잇지 않는다', async () => {
  for (const name of ['제안 만료', '실패']) {
    const { recovery, sent, take, view } = setup();
    recovery.restore();
    await take(CURRENT).ok(current({ state_version: 2 }, offer()));
    await take(PATH).ok(detail({ state_version: 2 }));
    if (name === '실패') {
      recovery.refresh();
      await take(CURRENT).fail(0, 'NETWORK');
    }
    recovery.refresh();
    const before = sent.length;
    const stop = recovery.subscribe(() => {
      if (view().stage !== 'LOADING') return;
      stop();
      recovery.refresh();
    });
    await take(CURRENT).ok(name === '실패' ? current({ call_id: 'call_2' }) : current({ state_version: 1 }, { server_time: '2026-12-28T00:10:45Z' }));
    assert.deepEqual(sent.slice(before), [CURRENT], name);
  }
});

test('다른 호출을 열다 current에서 본 번호도 기억한다 (A에서 B 2→B 1→B 2)', async () => {
  const { recovery, take, view } = setup();
  const showB = async (version: number) => {
    await take('/customer/calls/call_2').ok(detail({ call_id: 'call_2', state_version: version }));
    await take(CURRENT).ok(current({ call_id: 'call_2', state_version: version }, offer()));
  };
  recovery.open('call_1');
  await take(PATH).ok(detail({ state_version: 7 }));
  await take(CURRENT).ok(current({ call_id: 'call_2', state_version: 2 }, offer()));
  assert.deepEqual(view(), { stage: 'RECHECK', callId: 'call_1' }, '명시한 대상은 그대로다');
  recovery.open('call_2');
  await showB(1);
  assert.deepEqual(recovery.getState(), { view: { stage: 'RECHECK', callId: 'call_2' }, detail: null, isLoading: false });
  recovery.refresh();
  await showB(2);
  assert.equal(view().stage, 'PROPOSAL', 'A의 번호와 섞지 않는다');
});

test('늦거나 잘못됐거나 앞 계정에서 온 다른 호출의 번호는 기억하지 않는다', async () => {
  for (const name of ['늦은 답', '잘못된 번호', '잘못된 ID', '앞 계정']) {
    const { recovery, take, view } = setup();
    recovery.open('call_1');
    await take(PATH).ok(detail());
    const answer = take(CURRENT);
    if (name === '늦은 답') recovery.open('call_2');
    const over = name === '잘못된 번호' ? { call_id: 'call_2', state_version: 9.5 } : name === '잘못된 ID' ? { call_id: 2, state_version: 9 } : { call_id: 'call_2', state_version: 9 };
    await answer.ok(current(over));
    if (name === '앞 계정') recovery.setSession('b');
    else if (name !== '늦은 답') assert.deepEqual(view(), { stage: 'RECHECK', callId: 'call_1' }, name);
    recovery.open('call_2');
    await take('/customer/calls/call_2').ok(detail({ call_id: 'call_2', state_version: 1 }));
    await take(CURRENT).ok(current({ call_id: 'call_2', state_version: 1 }));
    assert.deepEqual(view(), { stage: 'SEARCHING', callId: 'call_2' }, name);
  }
});

test('번호는 안전한 0 이상의 정수만 받는다', async () => {
  for (const wrong of [-1, 1.5, '3', null, undefined, NaN, 2 ** 53]) {
    const { recovery, view, show } = setup();
    recovery.open('call_1');
    await show({ state_version: wrong });
    assert.deepEqual(view(), { stage: 'RECHECK', callId: 'call_1' }, String(wrong));
    recovery.refresh();
    await show({ state_version: 0 });
    assert.equal(view().stage, 'SEARCHING', '잘못된 번호를 기억하지 않는다');
  }
});

test('번호가 같아도 내 탑승과 하차는 반영한다', async () => {
  const { recovery, view, show } = setup();
  const seen: string[] = [];
  recovery.open('call_1');
  for (const [mine, trip] of [['WAITING', 'ASSIGNED'], ['BOARDED', 'ASSIGNED'], ['BOARDED', 'IN_PROGRESS'], ['ALIGHTED', 'IN_PROGRESS']]) {
    await show({ status: 'BOARDED', state_version: 4 }, { ...riding(mine, trip), my_share: { link: 'share_old' }, pin: '1234' }, 'trip_1');
    seen.push(view().stage);
    if (mine !== 'ALIGHTED') recovery.refresh();
  }
  assert.deepEqual(seen, ['PICKUP', 'RIDING', 'RIDING', 'LEFT']);
  assert.deepEqual(view(), { stage: 'LEFT', callId: 'call_1', status: 'ALIGHTED' });
  assert.doesNotMatch(JSON.stringify(recovery.getState()), /1234|share_old/);
});

test('통신에 실패하면 원래 ID와 마지막 확인 시각을 남기고 다시 시도한다', async () => {
  const { recovery, clock, take, view, show } = setup();
  recovery.open('call_1');
  await take(PATH).fail(500);
  assert.deepEqual(view(), { stage: 'FAILED', callId: 'call_1', checkedAt: null });
  recovery.refresh();
  await show({});
  clock.at = 9000;
  recovery.refresh();
  await take(PATH).ok(detail());
  await take(CURRENT).fail(0, 'NETWORK');
  assert.deepEqual(recovery.getState(), { view: { stage: 'FAILED', callId: 'call_1', checkedAt: 1000 }, detail: null, isLoading: false });
  recovery.refresh();
  await show({});
  assert.equal(view().stage, 'SEARCHING');
});

test('자동 복원이 실패해도 보던 호출의 ID를 남긴다', async () => {
  const { recovery, take, view } = setup();
  recovery.restore();
  await take(CURRENT).fail(0, 'NETWORK');
  assert.deepEqual(view(), { stage: 'FAILED', callId: null, checkedAt: null });
  recovery.refresh();
  await take(CURRENT).ok(current());
  await take(PATH).fail(0, 'NETWORK');
  assert.deepEqual(view(), { stage: 'FAILED', callId: 'call_1', checkedAt: null });
  recovery.refresh();
  await take(CURRENT).fail(0, 'NETWORK');
  assert.deepEqual(view(), { stage: 'FAILED', callId: 'call_1', checkedAt: null });
});

test('명시해 연 호출을 본 뒤 자동 복원이 처음부터 실패하면 ID와 확인 시각만 남긴다', async () => {
  const shown: [string, object, object, string | null][] = [
    ['PROPOSAL', {}, offer(), null],
    ['RIDING', { status: 'BOARDED' }, riding('BOARDED'), 'trip_1'],
  ];
  for (const [stage, call, rest, trip] of shown) {
    const { recovery, clock, take, view, show } = setup();
    const failed = { view: { stage: 'FAILED', callId: 'call_1', checkedAt: 1000 }, detail: null, isLoading: false };
    recovery.open('call_1');
    await show(call, rest, trip);
    assert.equal(view().stage, stage);
    clock.at = 9000;
    recovery.restore();
    assert.deepEqual(recovery.getState(), { view: { stage: 'LOADING', callId: null }, detail: null, isLoading: true });
    await take(CURRENT).fail(0, 'NETWORK');
    assert.deepEqual(recovery.getState(), failed);
    recovery.refresh();
    await take(CURRENT).fail(500);
    assert.deepEqual(recovery.getState(), failed);
    recovery.open('call_2');
    await take('/customer/calls/call_2').fail(0, 'NETWORK');
    assert.deepEqual(view(), { stage: 'FAILED', callId: 'call_2', checkedAt: null }, '명시한 호출에는 남긴 ID를 쓰지 않는다');
  }
});

test('진행 중이 아니게 된 호출의 ID는 자동 복원 실패에 되살리지 않는다', async () => {
  const cases: [string, (s: ReturnType<typeof setup>) => Promise<void> | void, number | null][] = [
    ['자동 복원의 null', (s) => (s.recovery.restore(), s.take(CURRENT).ok(null)), 1000],
    ['명시 조회 중 current null', async (s) => {
      s.recovery.refresh();
      await s.take(PATH).ok(detail());
      await s.take(CURRENT).ok(null);
    }, null],
    ['상세 권한 거부', (s) => (s.recovery.refresh(), s.take(PATH).fail(403, 'NOT_CALL_MEMBER')), null],
    ['current 권한 거부', (s) => (s.recovery.restore(), s.take(CURRENT).fail(403, 'FORBIDDEN')), null],
    ['다른 호출에서 로그인 만료', (s) => (s.recovery.open('call_2'), s.take('/customer/calls/call_2').fail(401, 'UNAUTHORIZED')), null],
    ['로그아웃', (s) => (s.recovery.setSession(null), s.recovery.setSession('a')), null],
    ['계정 교체', (s) => s.recovery.setSession('b'), null],
    ['종료', (s) => (s.recovery.refresh(), s.take(PATH).ok(detail({ status: 'CANCELED', state_version: 1 }))), null],
    ['자동 복원에서 종료', async (s) => {
      s.recovery.restore();
      await s.take(CURRENT).ok(current());
      await s.take(PATH).ok(detail({ status: 'COMPLETED', state_version: 1 }));
      assert.equal(s.view().stage, 'ENDED');
    }, null],
    ['개인 종료', (s) => (s.recovery.refresh(), s.show({ status: 'BOARDED', state_version: 1 }, riding('ALIGHTED', 'IN_PROGRESS'), 'trip_1')), null],
  ];
  for (const [name, finish, checkedAt] of cases) {
    const s = setup();
    s.recovery.open('call_1');
    await s.show({});
    assert.equal(s.view().stage, 'SEARCHING', name);
    await finish(s);
    s.recovery.restore();
    await s.take(CURRENT).fail(0, 'NETWORK');
    assert.deepEqual(s.recovery.getState(), { view: { stage: 'FAILED', callId: null, checkedAt }, detail: null, isLoading: false }, name);
  }
});

test('끝난 뒤 옛 current를 받고 상세가 실패해도 끝난 호출의 ID와 시각을 되살리지 않는다', async () => {
  const left = { status: 'BOARDED', state_version: 3 };
  const cases: [string, Current | null, CallDetail | null, number | null][] = [
    ['ENDED', current({ state_version: 2 }), detail({ status: 'CANCELED', state_version: 3 }), null],
    ['LEFT', current(left, riding('ALIGHTED', 'IN_PROGRESS')), detail({ ...left, trip_id: 'trip_1' }), null],
    ['NONE', null, null, 5000],
  ];
  for (const [stage, nextCurrent, nextDetail, checkedAt] of cases) {
    const { recovery, clock, take, view } = setup();
    recovery.restore();
    await take(CURRENT).ok(current({ state_version: 2 }));
    await take(PATH).ok(detail({ state_version: 2 }));
    clock.at = 5000;
    recovery.refresh();
    await take(CURRENT).ok(nextCurrent);
    if (nextDetail) await take(PATH).ok(nextDetail);
    assert.equal(view().stage, stage);
    clock.at = 9000;
    recovery.refresh();
    await take(CURRENT).ok(current({ state_version: 1 }));
    await take(PATH).fail(0, 'NETWORK');
    assert.deepEqual(recovery.getState(), { view: { stage: 'FAILED', callId: null, checkedAt }, detail: null, isLoading: false }, stage);
  }
});

test('자동 복원의 최신 current가 개인 종료를 알리고 상세가 실패하면 그 호출의 ID와 시각을 남기지 않는다', async () => {
  for (const mine of ['ALIGHTED', 'NO_SHOW']) {
    for (const version of [2, 3]) {
      const name = `${mine} ${version}`;
      const { recovery, clock, take, view } = setup();
      const forgotten = { view: { stage: 'FAILED', callId: null, checkedAt: null }, detail: null, isLoading: false };
      recovery.restore();
      await take(CURRENT).ok(current({ status: 'BOARDED', state_version: 2 }, riding('BOARDED')));
      await take(PATH).ok(detail({ status: 'BOARDED', state_version: 2, trip_id: 'trip_1' }));
      assert.equal(view().stage, 'RIDING', name);
      clock.at = 9000;
      recovery.refresh();
      await take(CURRENT).ok(current({ status: 'BOARDED', state_version: version }, riding(mine, 'IN_PROGRESS')));
      await take(PATH).fail(0, 'NETWORK');
      assert.deepEqual(recovery.getState(), forgotten, name);
      recovery.refresh();
      await take(CURRENT).fail(0, 'NETWORK');
      assert.deepEqual(recovery.getState(), forgotten, name);
      recovery.open('call_1');
      await take(PATH).fail(0, 'NETWORK');
      assert.deepEqual(view(), { stage: 'FAILED', callId: 'call_1', checkedAt: 1000 }, `${name}: 명시한 호출은 원래 ID를 남긴다`);
    }
  }
});

test('옛 current를 받고 상세가 실패하면 진행 중인 호출의 ID와 시각을 남긴다', async () => {
  for (const activeId of ['call_1', 'call_2']) {
    for (const status of [0, 403]) {
      const { recovery, clock, take, view } = setup();
      recovery.restore();
      await take(CURRENT).ok(current({ state_version: 2 }));
      await take(PATH).ok(detail({ state_version: 2 }));
      clock.at = 5000;
      recovery.refresh();
      await take(CURRENT).ok(current({ call_id: activeId, state_version: 2 }));
      await take(`/customer/calls/${activeId}`).ok(detail({ call_id: activeId, state_version: 2 }));
      clock.at = 9000;
      recovery.refresh();
      await take(CURRENT).ok(current({ state_version: 1 }));
      await take(PATH).fail(status, 'WHY');
      if (status === 403) {
        assert.deepEqual(view(), { stage: 'UNAVAILABLE', code: 'WHY' });
        recovery.refresh();
        await take(CURRENT).fail(0, 'NETWORK');
      }
      // 거부된 호출이 진행 중인 호출일 때만 ID를 지운다
      const expected = status === 403 && activeId === 'call_1' ? { callId: null, checkedAt: null } : { callId: activeId, checkedAt: 5000 };
      assert.deepEqual(view(), { stage: 'FAILED', ...expected }, `${activeId} ${status}`);
    }
  }
});

test('다른 호출의 종료나 거부는 진행 중인 호출의 ID를 지우지 않는다', async () => {
  for (const ended of [true, false]) {
    const { recovery, take, view, show } = setup();
    recovery.open('call_1');
    await show({});
    recovery.open('call_2');
    const other = take('/customer/calls/call_2');
    await (ended ? other.ok(detail({ call_id: 'call_2', status: 'COMPLETED' })) : other.fail(404, 'CALL_NOT_FOUND'));
    recovery.restore();
    await take(CURRENT).fail(0, 'NETWORK');
    assert.deepEqual(view(), { stage: 'FAILED', callId: 'call_1', checkedAt: 1000 });
  }
});

test('권한 오류면 보던 정보를 지운다', async () => {
  for (const [status, code] of [[401, 'UNAUTHORIZED'], [403, 'NOT_CALL_MEMBER'], [404, 'CALL_NOT_FOUND']] as const) {
    const { recovery, take, show } = setup();
    recovery.open('call_1');
    await show({});
    assert.ok(recovery.getState().detail);
    recovery.refresh();
    await take(PATH).fail(status, code);
    assert.deepEqual(recovery.getState(), { view: { stage: 'UNAVAILABLE', code }, detail: null, isLoading: false });
  }
});

test('요청을 보내다 바로 실패해도 조회 중에 멈추지 않는다', async () => {
  const recovery = createRecovery({
    request: () => {
      throw new TypeError('offline');
    },
  });
  recovery.setSession('a');
  await recovery.open('call_1');
  assert.deepEqual(recovery.getState(), { view: { stage: 'FAILED', callId: 'call_1', checkedAt: null }, detail: null, isLoading: false });
});

test('승객 앱의 공유 api.request로 그대로 동작한다', async () => {
  const answers: Record<string, [number, unknown, string | null]> = { [CURRENT]: [200, null, null], [PATH]: [403, null, 'NOT_CALL_MEMBER'] };
  const urls: string[] = [];
  const api = createApi({
    app: 'customer',
    baseUrl: 'http://api',
    store: { read: async () => ({ access_token: 'a', refresh_token: 'r' }), write: async () => {} },
    fetch: async (url) => {
      urls.push(String(url));
      const [status, data, error] = answers[String(url).replace('http://api/api/v1', '')];
      return new Response(JSON.stringify({ status_code: status, message: '안내', data, error }), { status });
    },
  });
  await api.load();
  const recovery = createRecovery({ request: api.request });
  recovery.setSession('a');
  await recovery.restore();
  assert.deepEqual(recovery.getState().view, { stage: 'NONE' });
  await recovery.open('call_1');
  assert.deepEqual(recovery.getState().view, { stage: 'UNAVAILABLE', code: 'NOT_CALL_MEMBER' });
  answers[PATH] = [200, detail(), null];
  answers[CURRENT] = [200, current(), null];
  await recovery.refresh();
  assert.deepEqual(recovery.getState().view, { stage: 'SEARCHING', callId: 'call_1' });
  assert.equal(urls[0], 'http://api/api/v1/customer/calls/current');
});
