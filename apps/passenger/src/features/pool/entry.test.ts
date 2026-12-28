import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { Dispatch } from './api.ts';
import { readEntry, viewOf, type CallDetail, type CallEntry } from './entry.ts';
import { createLive, createVersions, type Live } from './state.ts';

const failed = (status: number) => Object.assign(new Error('안내'), { status, code: 'X' });
const detail = (state_version = 4, change: Partial<CallDetail> = {}): CallDetail => ({ call_id: 'call_1', mode: 'EXTERNAL_POOL', state_version, ...change });
const dispatch = (state_version = 4, change: Partial<Dispatch> = {}): Dispatch => ({
  call_id: 'call_1', call_status: 'PROVISIONAL', dispatch_status: 'WAITING_REPRESENTATIVES', trip: null, state_version,
  proposal: { proposal_id: 'prop_1', status: 'REP_PENDING', expires_at: '2026-12-29T10:00:30Z', decision: null, close_reason: null }, ...change,
});
const summary = (change: object) => ({ ...dispatch().proposal!, ...change });
const entry = (change: Partial<Dispatch> = {}, mode = 'EXTERNAL_POOL'): CallEntry => ({ mode, dispatch: dispatch(4, change) });

test('외부 동승만 매칭 화면과 제안 화면을 열고, 다른 호출은 기존 안내를 보여 준다', () => {
  assert.deepEqual(viewOf(entry(), 4), { type: 'PROPOSAL', key: 'prop_1/4', proposalId: 'prop_1' });
  for (const dispatch_status of ['SEARCHING', 'WAITING_DRIVER', 'CONFIRMING', 'NEW_STATUS']) {
    assert.deepEqual(viewOf(entry({ dispatch_status }), 4), { type: 'MATCHING', key: `PROVISIONAL/${dispatch_status}`, isEnded: false });
  }
  for (const mode of ['PARTY_ONLY', 'NEW_MODE']) {
    assert.deepEqual(viewOf(entry({}, mode), 4), { type: 'WAITING', stage: 'PROPOSAL' }, mode);
    assert.deepEqual(viewOf(entry({ dispatch_status: 'SEARCHING' }, mode), 4), { type: 'WAITING', stage: 'MATCHING' }, mode);
    assert.deepEqual(viewOf(entry({ dispatch_status: 'ENDED' }, mode), 4), { type: 'WAITING', stage: 'ENDED' }, mode);
  }
});

test('배정되면 방식과 상관없이 승차 안내로 가고, 아직 읽지 못했으면 확인 중이다', () => {
  for (const mode of ['EXTERNAL_POOL', 'PARTY_ONLY']) assert.deepEqual(viewOf(entry({ dispatch_status: 'ASSIGNED' }, mode), 4), { type: 'PICKUP' });
  assert.deepEqual(viewOf(null, 0), { type: 'CHECKING' });
});

test('취소됐거나 끝났거나 답할 수 없는 제안은 열지 않는다', () => {
  assert.deepEqual(viewOf(entry({ call_status: 'CANCELED', dispatch_status: 'ENDED' }), 4), { type: 'MATCHING', key: 'CANCELED/ENDED', isEnded: true });
  assert.equal(viewOf(entry({ dispatch_status: 'SEARCHING', proposal: summary({ status: 'CLOSED' }) }), 4).type, 'MATCHING');
  for (const proposal of [null, summary({ status: 'CLOSED' }), summary({ status: 'DRIVER_PENDING' }), summary({ proposal_id: '../me' }), summary({ proposal_id: '' })]) {
    assert.equal(viewOf(entry({ proposal }), 4).type, 'MATCHING', JSON.stringify(proposal));
  }
});

test('더 높은 번호를 보았으면 앞의 제안과 배정을 거두고, 매칭 화면은 편집을 잃지 않게 그대로 둔다', () => {
  assert.deepEqual(viewOf(entry(), 5), { type: 'CHECKING' });
  assert.deepEqual(viewOf(entry({ dispatch_status: 'ASSIGNED' }), 5), { type: 'CHECKING' });
  const searching = { call_status: 'REQUESTED', dispatch_status: 'SEARCHING' };
  assert.deepEqual(viewOf(entry(searching), 5), viewOf({ mode: 'EXTERNAL_POOL', dispatch: dispatch(5, searching) }, 5));
  assert.notDeepEqual(viewOf(entry(), 4), viewOf({ mode: 'EXTERNAL_POOL', dispatch: dispatch(5) }, 5), '제안 화면은 새 번호로 다시 연다');
});

test('상세와 배차의 호출이나 번호가 어긋나거나 뒤로 가면 한 번만 다시 읽고, 그래도 어긋나면 쓰지 않는다', async () => {
  const run = async (answers: [CallDetail, Dispatch][], isCurrent = () => true) => {
    let reads = 0;
    const accept = createVersions()('ses_1', 'call_1');
    accept({ call_id: 'call_1', state_version: 4 });
    const read = { dispatch: async () => answers[reads++][1], detail: async () => answers[reads - 1][0] };
    const seen = await readEntry(read, accept, { isCurrent }).then((one) => one.dispatch.state_version, () => null);
    return [reads, seen];
  };
  assert.deepEqual(await run([[detail(4), dispatch(4)]]), [1, 4]);
  assert.deepEqual(await run([[detail(4), dispatch(5)], [detail(5), dispatch(5)]]), [2, 5]);
  assert.deepEqual(await run([[detail(3), dispatch(3)], [detail(4), dispatch(4)]]), [2, 4]);
  assert.deepEqual(await run([[detail(3), dispatch(3)], [detail(3), dispatch(3)]]), [2, null]);
  assert.deepEqual(await run([[detail(4, { call_id: 'call_2' }), dispatch(4)], [detail(4), dispatch(4)]]), [2, 4]);
  assert.deepEqual(await run([[detail(4), dispatch(5)], [detail(5), dispatch(5)]], () => false), [1, null], '떠난 화면은 다시 읽지 않는다');
});

// 이미 4번을 본 로그인으로 진입한다. 요청한 순서와 열린 화면(실패하면 안내), 기억한 번호를 돌려준다
async function enter(dispatches: (Dispatch | Error)[], details: (CallDetail | Error)[] = [], isCurrent = () => true) {
  const versions = createVersions();
  const accept = versions('ses_1', 'call_1');
  accept({ call_id: 'call_1', state_version: 4 });
  const calls: string[] = [];
  const next = async <T>(name: string, answers: (T | Error)[]): Promise<T> => {
    calls.push(name);
    const answer = answers.shift();
    if (answer === undefined) throw new Error(`준비하지 않은 ${name} 요청`);
    if (answer instanceof Error) throw answer;
    return answer;
  };
  const read = { dispatch: () => next<Dispatch>('dispatch', dispatches), detail: () => next<CallDetail>('detail', details) };
  const top = () => versions.top('ses_1', 'call_1');
  const result = await readEntry(read, accept, { isCurrent }).then((one) => viewOf(one, top()).type, (e: Error) => e.message);
  return [calls.join(' '), result, top()];
}

const assigned = (state_version = 4, change: Partial<Dispatch> = {}) => dispatch(state_version, { call_status: 'CONFIRMED', dispatch_status: 'ASSIGNED', ...change });
const BLOCKED = '최신 호출 상태가 아니다';

test('최신 배정이면 상세를 요청하지 않고 승차 안내로 간다', async () => {
  assert.deepEqual(await enter([assigned()]), ['dispatch', 'PICKUP', 4]);
  assert.deepEqual(await enter([assigned(5)], [failed(503)]), ['dispatch', 'PICKUP', 5]);
});

test('낡았거나 다른 호출이거나 번호가 잘못된 배정으로는 승차 안내를 열지 않는다', async () => {
  for (const wrong of [assigned(3), assigned(5, { call_id: 'call_2' }), assigned(-1), assigned(4.5)]) {
    assert.deepEqual(await enter([wrong, wrong]), ['dispatch dispatch', BLOCKED, 4], JSON.stringify(wrong));
    assert.deepEqual(await enter([wrong, assigned(5)]), ['dispatch dispatch', 'PICKUP', 5], '다시 읽은 최신 배정은 연다');
    assert.deepEqual(await enter([wrong, dispatch()], [detail()]), ['dispatch dispatch detail', 'PROPOSAL', 4], '배정이 아니면 상세와 맞춘다');
  }
  assert.deepEqual(await enter([assigned(3), assigned()], [], () => false), ['dispatch', BLOCKED, 4], '떠난 화면은 다시 읽지 않는다');
});

test('배정 전에는 배차 다음에 상세를 읽고, 어느 쪽이든 거절되거나 실패하면 그대로 알린다', async () => {
  assert.deepEqual(await enter([dispatch()], [detail()]), ['dispatch detail', 'PROPOSAL', 4]);
  assert.deepEqual(await enter([dispatch()], [failed(403)]), ['dispatch detail', '안내', 4]);
  assert.deepEqual(await enter([failed(403)]), ['dispatch', '안내', 4]);
  assert.deepEqual(await enter([dispatch(5), assigned(6)], [detail(6)]), ['dispatch detail dispatch', 'PICKUP', 6], '그사이 배정되면 다시 읽어 승차 안내로 간다');
});

test('배차를 기다리는 동안 떠났거나 로그인이 바뀌었으면 상세를 요청하지 않고 본 번호만 남긴다', async () => {
  assert.deepEqual(await enter([dispatch(5)], [detail(5)], () => false), ['dispatch', BLOCKED, 5]);
});

// 진입 화면처럼 조회와 번호를 잇는다. 답은 시험에서 하나씩 준다
function screenOf() {
  const versions = createVersions();
  const login = { session: 'ses_1' };
  const view: Live<CallEntry> = { seen: null, failure: null, busy: false };
  const live = createLive<CallEntry>(() => login.session === 'ses_1', (change) => void Object.assign(view, change));
  const reads: { done: (pair: [CallDetail, Dispatch]) => void; fail: (e: unknown) => void }[] = [];
  const load = () =>
    live.load((turn) => {
      let pair: Promise<[CallDetail, Dispatch]>;
      const read = {
        dispatch: async () => (await (pair = new Promise((done, fail) => void reads.push({ done, fail }))))[1],
        detail: async () => (await pair)[0],
      };
      return readEntry(read, versions('ses_1', 'call_1'), turn);
    });
  const type = () => viewOf(view.seen?.value ?? null, versions.top('ses_1', 'call_1')).type;
  return { versions, login, view, reads, load, type };
}

async function openProposal() {
  const screen = screenOf();
  const first = screen.load();
  screen.reads[0].done([detail(), dispatch()]);
  await first;
  assert.equal(screen.type(), 'PROPOSAL');
  return screen;
}

test('권한이 거절되면 제안을 거두고, 연결만 끊겼으면 화면을 두고 다시 시도하게 한다', async () => {
  for (const [status, type] of [[401, 'CHECKING'], [403, 'CHECKING'], [404, 'CHECKING'], [0, 'PROPOSAL'], [503, 'PROPOSAL']] as const) {
    const { view, reads, load, type: now } = await openProposal();
    const again = load();
    reads[1].fail(failed(status));
    await again;
    assert.deepEqual([now(), view.failure?.message], [type, '안내'], String(status));
    const retry = load();
    reads[2].done([detail(5), dispatch(5)]);
    await retry;
    assert.deepEqual([now(), view.failure], ['PROPOSAL', null], String(status));
  }
});

test('늦게 온 앞선 조회는 취소된 호출의 제안을 되살리지 않는다', async () => {
  const { reads, load, type } = await openProposal();
  const old = load();
  const latest = load();
  reads[2].done([detail(6), dispatch(6, { call_status: 'CANCELED', dispatch_status: 'ENDED' })]);
  await new Promise((done) => setTimeout(done, 5));
  reads[1].done([detail(5), dispatch(5)]);
  await Promise.all([old, latest]);
  assert.deepEqual([type(), reads.length], ['MATCHING', 3]);
});

test('로그인이 바뀐 뒤에 온 답은 쓰지 않고, 다른 로그인이 본 번호는 섞이지 않는다', async () => {
  const { versions, login, view, reads, load, type } = screenOf();
  const first = load();
  login.session = 'ses_2';
  reads[0].done([detail(), dispatch()]);
  await first;
  assert.deepEqual([view.seen, type()], [null, 'CHECKING']);
  await load();
  assert.equal(reads.length, 1);
  assert.equal(versions.top('ses_2', 'call_1'), 0);
});
