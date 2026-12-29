import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createApi } from '../../../../packages/shared/src/api.ts';
import {
  NOT_READY, acceptBlockers, acceptBody, checkReady, createDetailSession, createGroupSession, createMemories, createPartyApi, createPartySession, createResponseSession,
  failureKind, isMobile, newMemory, readEligibility, readinessFor, timeInput, timeText, toReadyAt, unsureAnswer,
  type DetailState, type GroupBody, type GroupState, type Membership, type PartyState, type Readiness, type Request, type ResponseState,
} from './api.ts';

type Sent = { method: string; path: string; body: any; key?: string };

const fail = (status: number, code: string) => Object.assign(new Error(`안내 ${code}`), { status, code });
const network = () => fail(0, 'NETWORK');

const rawGroup = (count = 1, changes = {}) => ({
  group_id: 'g1', confirmed_count: count,
  members: Array.from({ length: count }, (_, i) => ({
    participant_id: `p${i + 1}`, role: '확인 전', invite_status: 'ACCEPTED', display_name: `회원${i + 1}`,
    dropoff: { name: '남의 집', address: '서울 비밀로 3' }, is_phone_verified: true,
  })),
  ...changes,
});
const rawInvitation = { invitation_id: 'i1', invite_status: 'PENDING', expires_at: '2026-12-28T03:10:00Z' };

const CURRENT = '/customer/groups/current';
const CURRENT_CALL = '/customer/calls/current';
const rawCurrent = (mine: Membership, changes = {}) => ({
  group_id: mine.groupId, participant_id: mine.participantId, role: mine.participantId === 'p1' ? 'REPRESENTATIVE' : 'MEMBER', mode: 'PARTY_ONLY',
  origin: null, ready_at: '2100-01-01T00:00:00Z', ...changes,
});

// 내 일행과 진행 중인 호출을 찾는 조회에는 found가 준 일행과 "호출 없음"으로 답하고 sent에 세지 않는다. 그 조회 자체는 아래 복구 시험이 routed로 본다
function server(...answers: (unknown | Promise<unknown>)[]) {
  return serverFor(() => null, answers);
}

function serverFor(found: () => Membership | null, answers: unknown[]) {
  const sent: Sent[] = [];
  const request = (async (method: string, path: string, options: { body?: unknown; idempotencyKey?: string } = {}) => {
    if (path === CURRENT_CALL) return null;
    if (path === CURRENT) return found() && rawCurrent(found()!);
    sent.push({ method, path, body: options.body, key: options.idempotencyKey });
    assert.ok(answers.length, `준비하지 않은 요청: ${method} ${path}`);
    const answer = await answers.shift();
    if (answer instanceof Error) throw answer;
    return answer;
  }) as Request;
  return { api: createPartyApi(request), sent };
}

function held<T>() {
  let release = (_: T) => {};
  const answer = new Promise<T>((done) => (release = done));
  return { answer, release };
}

const newKeys = () => {
  let n = 0;
  return () => `k${++n}`;
};

function responseScreen(...answers: unknown[]) {
  const { api, sent } = server(...answers);
  const seen: ResponseState[] = [];
  const session = createResponseSession(api, newKeys(), (state) => seen.push(state));
  session.enter();
  return { sent, session, state: () => seen.at(-1)! };
}

const READY: Readiness = {
  isPhoneVerified: true, hasRequiredConsents: true, isPaymentReady: true, methodId: 'pay-1', needsPoolConsent: true, needsMixedConsent: false,
  dropoff: { name: '나역', address: '서울 나로 2', lat: 37.5, lng: 127 },
};

test('명세 초안의 주소와 본문으로 보낸다', async () => {
  const { api, sent } = server(rawInvitation, rawGroup(1), { invite_status: 'DECLINED' });
  assert.deepEqual(await api.invite('g/1', 'a'), { invitationId: 'i1', expiresAt: '2026-12-28T03:10:00Z' });
  assert.deepEqual(await api.members('g1'), {
    groupId: 'g1', confirmedCount: 1, members: [{ participantId: 'p1', name: '회원1', status: 'ACCEPTED' }],
  });
  assert.equal(await api.respond('i1', { decision: 'DECLINED' }, 'b'), 'DECLINED');
  assert.deepEqual(sent, [
    { method: 'POST', path: '/customer/groups/g%2F1/invitations', body: { channel: 'LINK', phone: null }, key: 'a' },
    { method: 'GET', path: '/customer/groups/g1/members', body: undefined, key: undefined },
    { method: 'POST', path: '/customer/invitations/i1/responses', body: { decision: 'DECLINED' }, key: 'b' },
  ]);
});

test('다른 사람의 하차지와 연락처는 화면에 넘기지 않는다', async () => {
  const group = rawGroup(2);
  Object.assign(group.members[1], { address: '서울 비밀로 3', phone: '01000000000' });
  const { api } = server(group);
  assert.doesNotMatch(JSON.stringify(await api.members('g1')), /비밀로|남의 집|0100/);
});

test('확인되지 않은 것이 하나라도 있으면 수락할 수 없다', () => {
  assert.deepEqual(acceptBlockers(READY, { pool: true, mixed: false }), []);
  assert.equal(acceptBlockers(NOT_READY, { pool: true, mixed: true }).length, 4);
  assert.deepEqual(acceptBlockers(READY, { pool: false, mixed: true }), ['외부 동승 동의']);
  assert.deepEqual(acceptBlockers({ ...READY, needsMixedConsent: true }, { pool: true, mixed: false }), ['혼성 동승 동의']);
  for (const change of [
    { isPhoneVerified: false }, { hasRequiredConsents: false }, { isPaymentReady: false }, { methodId: null }, { methodId: '' }, { methodId: ' \t ' }, { dropoff: null },
    { dropoff: { ...READY.dropoff!, lat: NaN } }, { dropoff: { ...READY.dropoff!, lng: 181 } }, { dropoff: { ...READY.dropoff!, address: ' ' } },
  ]) {
    assert.equal(acceptBlockers({ ...READY, ...change }, { pool: true, mixed: false }).length, 1, JSON.stringify(change));
    assert.throws(() => acceptBody({ ...READY, ...change }, { pool: true, mixed: false }));
  }
  for (const methodId of ['pay-1', ' pay-1 ']) {
    assert.deepEqual(acceptBody({ ...READY, methodId }, { pool: true, mixed: false }), {
      decision: 'ACCEPTED', dropoff: READY.dropoff, method_id: 'pay-1', is_pool_agreed: true, is_mixed_agreed: false,
    });
  }
});

test('확인이 없어도 거절은 보낼 수 있다', async () => {
  const { sent, session, state } = responseScreen({ invite_status: 'DECLINED' });
  await session.respond('i1', { decision: 'DECLINED' });
  assert.deepEqual(sent[0].body, { decision: 'DECLINED' });
  assert.equal(state().result, 'DECLINED');
});

test('통신이 끊기면 같은 키로, 내용이 바뀌면 다른 키로 보낸다', async () => {
  const { sent, session, state } = responseScreen(network(), fail(503, 'UNKNOWN'), fail(409, 'GROUP_FULL'), { invite_status: 'DECLINED' });
  const body = acceptBody(READY, { pool: true, mixed: false });
  await session.respond('i1', body);
  assert.equal(state().error, '안내 NETWORK');
  await session.respond('i1', body);
  await session.respond('i1', body);
  assert.equal(state().isClosed, false);
  await session.respond('i1', { decision: 'DECLINED' });
  assert.deepEqual(sent.map((one) => one.key), ['k1', 'k1', 'k1', 'k2']);
});

test('빠르게 두 번 눌러도 한 번만 보낸다', async () => {
  const { answer, release } = held<unknown>();
  const { sent, session, state } = responseScreen(answer);
  const taps = [session.respond('i1', { decision: 'DECLINED' }), session.respond('i1', { decision: 'DECLINED' })];
  assert.equal(state().isSending, true);
  release({ invite_status: 'DECLINED' });
  await Promise.all(taps);
  assert.equal(sent.length, 1);
  assert.equal(state().isSending, false);
});

test('만료되거나 없는 초대는 닫고, 인증이 없다는 답에는 거절할 길을 남긴다', async () => {
  for (const [error, isClosed] of [
    [fail(409, 'INVITATION_EXPIRED'), true], [fail(409, 'INVITATION_ALREADY_ANSWERED'), true], [fail(404, 'INVITATION_NOT_FOUND'), true],
    [fail(410, 'EXPIRED'), true], [fail(403, 'PHONE_VERIFICATION_REQUIRED'), false], [network(), false],
  ] as const) {
    const { session, state } = responseScreen(error);
    await session.respond('i1', { decision: 'DECLINED' });
    assert.equal(state().isClosed, isClosed, error.code);
    assert.equal(state().error, error.message);
  }
});

test('대상을 바꾸면 늦은 답을 버리고, 돌아와 다시 보내면 같은 키를 쓴다', async () => {
  const { answer, release } = held<unknown>();
  const { sent, session, state } = responseScreen(answer, { invite_status: 'DECLINED' });
  const late = session.respond('i1', { decision: 'DECLINED' });
  session.enter();
  release({ invite_status: 'DECLINED' });
  await late;
  assert.deepEqual([state().result, state().error, state().isSending], [null, '', false]);
  await session.respond('i1', { decision: 'DECLINED' });
  assert.deepEqual(sent.map((one) => one.key), ['k1', 'k1']);
  assert.equal(state().result, 'DECLINED');
});

test('초대 번호를 바꾼 뒤 화면을 떠나도 늦은 답을 버리고, 받은 결과는 다시 들어와도 남는다', async () => {
  const { answer, release } = held<unknown>();
  const { api } = server(answer, { invite_status: 'DECLINED' });
  let state: ResponseState | undefined;
  const session = createResponseSession(api, newKeys(), (next) => (state = next));
  const leave = session.enter();
  session.enter();
  const late = session.respond('i2', { decision: 'DECLINED' });
  leave();
  release({ invite_status: 'DECLINED' });
  await late;
  assert.equal(state!.result, null);
  session.enter();
  await session.respond('i2', { decision: 'DECLINED' });
  session.enter();
  assert.equal(state!.result, 'DECLINED');
});

function groupScreen(...answers: unknown[]) {
  const { api, sent } = server(...answers);
  const seen: GroupState[] = [];
  const session = createGroupSession(api, 'g1', newKeys(), (state) => seen.push(state));
  session.enter();
  return { sent, session, state: () => seen.at(-1)! };
}

test('초대에 성공하면 목록을 다시 읽고, 다시 초대할 때는 새 키를 쓴다', async () => {
  const slow = held<unknown>();
  const { sent, session, state } = groupScreen(
    rawGroup(1), slow.answer, rawInvitation, rawGroup(2), fail(409, 'INVITATION_EXISTS'), rawGroup(2));
  await session.load();
  const late = session.load();
  await session.invite();
  assert.deepEqual([state().group!.confirmedCount, state().invitation!.invitationId, state().error], [2, 'i1', '']);
  slow.release(rawGroup(1));
  await late;
  assert.equal(state().group!.confirmedCount, 2); // 늦게 온 옛 목록으로 되돌리지 않는다
  await session.invite();
  assert.deepEqual(sent.filter((one) => one.method === 'POST').map((one) => one.key), ['k1', 'k2']);
  assert.equal(state().error, '안내 INVITATION_EXISTS');
});

test('초대한 뒤 목록을 다시 읽지 못하면 초대는 남기고 알려 준다', async () => {
  const { session, state } = groupScreen(rawGroup(1), rawInvitation, network());
  await session.load();
  await session.invite();
  assert.deepEqual([state().invitation!.invitationId, state().group!.confirmedCount, state().isSending], ['i1', 1, false]);
  assert.match(state().error, /초대는 만들었지만.*안내 NETWORK/);
});

test('초대한 뒤 일행을 볼 수 없거나 일행이 사라졌으면 목록과 초대를 모두 지운다', async () => {
  for (const error of [fail(401, 'UNAUTHORIZED'), fail(403, 'NOT_GROUP_MEMBER'), fail(404, 'GROUP_NOT_FOUND')]) {
    const { session, state } = groupScreen(rawGroup(1), rawInvitation, error);
    await session.load();
    await session.invite();
    assert.deepEqual(state(), { group: null, invitation: null, isLoading: false, isSending: false, error: error.message });
  }
});

test('일행을 다시 읽을 때 볼 수 없으면 앞서 만든 초대도 지운다', async () => {
  const { session, state } = groupScreen(rawInvitation, rawGroup(1), fail(403, 'NOT_GROUP_MEMBER'));
  await session.invite();
  assert.equal(state().invitation!.invitationId, 'i1');
  await session.load();
  assert.deepEqual([state().group, state().invitation, state().error], [null, null, '안내 NOT_GROUP_MEMBER']);
});

const tick = () => new Promise((done) => setTimeout(done, 0));

test('초대를 보내는 동안 권한을 잃으면 늦은 답은 버리고 목록도 다시 읽지 않는다', async () => {
  for (const status of [401, 403]) {
    for (const answer of [rawInvitation, fail(409, 'INVITATION_EXISTS'), fail(403, 'LATE'), network()]) {
      const saving = held<unknown>();
      const { sent, session, state } = groupScreen(rawGroup(1), saving.answer, fail(status, 'X'), rawGroup(1), rawInvitation, rawGroup(2));
      await session.load();
      const late = session.invite();
      await session.load();
      assert.deepEqual(state(), { group: null, invitation: null, isLoading: false, isSending: true, error: '안내 X' });
      saving.release(answer);
      await late;
      assert.deepEqual(state(), { group: null, invitation: null, isLoading: false, isSending: false, error: '안내 X' });
      assert.equal(sent.length, 3);

      await session.load(); // 새 조회가 성공하면 목록은 보이지만 버린 초대는 돌아오지 않는다
      assert.deepEqual([state().group!.confirmedCount, state().invitation, state().error], [1, null, '']);
      await session.invite();
      assert.deepEqual([state().group!.confirmedCount, state().invitation!.invitationId], [2, 'i1']);
      assert.deepEqual(sent.filter((one) => one.method === 'POST').map((one) => one.key), ['k1', 'k1']);
    }
  }
});

test('초대 답과 권한을 잃었다는 조회 답이 연달아 와도 초대를 버리고 목록을 다시 읽지 않는다', async () => {
  for (const status of [401, 403]) {
    for (const answer of [rawInvitation, fail(409, 'INVITATION_EXISTS'), fail(403, 'LATE'), network()]) {
      for (const isSavedFirst of [true, false]) {
        const saving = held<unknown>();
        const reading = held<unknown>();
        const { sent, session, state } = groupScreen(saving.answer, reading.answer, rawGroup(1), rawInvitation, rawGroup(2));
        const both = [session.invite(), session.load()];
        if (isSavedFirst) saving.release(answer);
        reading.release(fail(status, 'X')); // 두 답 사이에 await가 없다
        if (!isSavedFirst) saving.release(answer);
        await Promise.all(both);
        assert.deepEqual(state(), { group: null, invitation: null, isLoading: false, isSending: false, error: '안내 X' });
        assert.equal(sent.length, 2);

        await session.load();
        await session.invite();
        assert.deepEqual([state().group!.confirmedCount, state().invitation!.invitationId], [2, 'i1']);
        assert.deepEqual(sent.filter((one) => one.method === 'POST').map((one) => one.key), ['k1', 'k1']);
      }
    }
  }
});

// 답이 온 뒤 화면에 닿기까지의 모든 순간에 화면을 바꿔 본다. 앞쪽은 답을 쓰기 전이고 뒤쪽은 쓴 다음이다
const MOMENTS = Array.from({ length: 12 }, (_, i) => i);
const passMoments = async (count: number) => {
  for (let i = 0; i < count; i++) await Promise.resolve();
};

test('초대 답이 온 직후 어느 순간에 화면을 바꿔도 이미 쓴 초대만 남고, 버린 초대는 같은 키로 다시 보낸다', async () => {
  const either = { ...rawGroup(1), ...rawInvitation }; // 초대 답으로도 목록 답으로도 읽힌다
  const used = new Set<boolean>();
  for (const moment of MOMENTS) {
    const saving = held<unknown>();
    const { sent, session, state } = groupScreen(saving.answer, either, either, either);
    const late = session.invite();
    saving.release(rawInvitation);
    await passMoments(moment);
    const isUsed = state().invitation !== null;
    const count = sent.length;
    session.enter();
    await late;
    assert.deepEqual([state().invitation !== null, sent.length, state().error, state().isSending], [isUsed, count, '', false], String(moment));
    await session.invite();
    assert.deepEqual(sent.filter((one) => one.method === 'POST').map((one) => one.key), ['k1', isUsed ? 'k2' : 'k1'], String(moment));
    used.add(isUsed);
  }
  assert.equal(used.size, 2);
});

test('응답 결과가 온 직후 어느 순간에 대상을 바꿔도 새 대상에 쓰지 않고, 버린 응답은 같은 키로 다시 보낸다', async () => {
  for (const answer of [{ invite_status: 'DECLINED' }, fail(409, 'INVITATION_EXPIRED')]) {
    const used = new Set<boolean>();
    for (const moment of MOMENTS) {
      const saving = held<unknown>();
      const { sent, session, state } = responseScreen(saving.answer, { invite_status: 'DECLINED' });
      const late = session.respond('i1', { decision: 'DECLINED' });
      saving.release(answer);
      await passMoments(moment);
      const { result, isSending } = state();
      session.enter();
      assert.equal(state().isSending, isSending); // 답을 쓰기 전에는 새 대상에서도 보내는 중이다
      await late;
      assert.deepEqual(state(), { result, isClosed: false, isCardLost: false, isSending: false, error: '' }, String(moment));
      await session.respond('i1', { decision: 'DECLINED' });
      assert.deepEqual(sent.map((one) => one.key), ['k1', result ? 'k2' : 'k1'], String(moment));
      used.add(!isSending);
    }
    assert.equal(used.size, 2);
  }
});

test('초대 뒤 목록을 읽는 동안 권한을 잃으면 그 목록이 와도 초대를 되살리지 않는다', async () => {
  for (const answer of [rawGroup(2), fail(503, 'X')]) {
    const slow = held<unknown>();
    const { session, state } = groupScreen(rawInvitation, slow.answer, fail(403, 'NOT_GROUP_MEMBER'));
    const late = session.invite();
    await tick();
    assert.equal(state().invitation!.invitationId, 'i1');
    await session.load();
    slow.release(answer);
    await late;
    assert.deepEqual(state(), { group: null, invitation: null, isLoading: false, isSending: false, error: '안내 NOT_GROUP_MEMBER' });
  }
});

test('볼 수 없는 동안 만든 초대는 새 조회가 성공한 뒤에 보여 준다', async () => {
  const { session, state } = groupScreen(fail(403, 'NOT_GROUP_MEMBER'), rawInvitation, network(), rawGroup(1));
  await session.load();
  await session.invite();
  assert.deepEqual([state().group, state().invitation], [null, null]);
  assert.match(state().error, /초대는 만들었지만.*안내 NETWORK/);
  await session.load();
  assert.deepEqual([state().group!.confirmedCount, state().invitation!.invitationId, state().error], [1, 'i1', '']);
});

test('초대할 권한이 없다는 답이면 바로 숨기고, 그 뒤에 시작한 조회로만 다시 보여 준다', async () => {
  for (const status of [401, 403]) {
    const slow = held<unknown>();
    const latest = held<unknown>();
    const { session, state } = groupScreen(rawGroup(1), slow.answer, fail(status, 'X'), latest.answer);
    await session.load();
    const past = session.load();
    const inviting = session.invite();
    await tick();
    assert.deepEqual([state().group, state().isSending], [null, true]);
    slow.release(rawGroup(1));
    await past;
    assert.equal(state().group, null);
    latest.release(rawGroup(2));
    await inviting;
    assert.deepEqual([state().group!.confirmedCount, state().invitation, state().error], [2, null, '안내 X']);
    assert.deepEqual([state().isLoading, state().isSending], [false, false]);
  }
});

test('오래된 목록 조회는 성공해도 실패해도 최신 오류와 로딩 표시를 바꾸지 않는다', async () => {
  for (const answer of [rawGroup(1), fail(500, 'OLD')]) {
    const slow = held<unknown>();
    const { session, state } = groupScreen(slow.answer, fail(403, 'NOT_GROUP_MEMBER'));
    const late = session.load();
    await session.load();
    slow.release(answer);
    await late;
    assert.deepEqual([state().group, state().error, state().isLoading], [null, '안내 NOT_GROUP_MEMBER', false]);
  }
  const old = held<unknown>();
  const latest = held<unknown>();
  const { session, state } = groupScreen(old.answer, latest.answer);
  const loads = [session.load(), session.load()];
  old.release(rawGroup(1));
  await loads[0];
  assert.deepEqual([state().group, state().isLoading], [null, true]);
  latest.release(rawGroup(2));
  await loads[1];
  assert.deepEqual([state().group!.confirmedCount, state().isLoading], [2, false]);
});

test('초대가 끊긴 뒤 먼저 시작한 목록 조회가 끝나도 초대 오류를 남긴다', async () => {
  for (const [answer, count] of [[rawGroup(1), 1], [fail(500, 'OLD'), undefined]] as const) {
    const slow = held<unknown>();
    const { session, state } = groupScreen(slow.answer, network());
    const late = session.load();
    await session.invite();
    slow.release(answer);
    await late;
    assert.deepEqual([state().group?.confirmedCount, state().error, state().isLoading], [count, '안내 NETWORK', false]);
  }
});

test('대기 중이라는 답이 없으면 초대가 만들어졌다고 하지 않고 같은 키로 다시 보낸다', async () => {
  const { sent, session, state } = groupScreen({ ...rawInvitation, invite_status: undefined }, { invite_status: 'PENDING' }, rawInvitation, rawGroup(1));
  for (let i = 0; i < 2; i++) {
    await session.invite();
    assert.equal(state().invitation, null);
    assert.match(state().error, /확인하지 못했어요/);
  }
  await session.invite();
  assert.equal(state().invitation!.invitationId, 'i1');
  assert.deepEqual(sent.slice(0, 3).map((one) => one.key), ['k1', 'k1', 'k1']);
});

test('다른 일행의 목록은 거부하고, 대기·거절·만료를 구분한다', async () => {
  const members = ['PENDING', 'ACCEPTED', 'DECLINED', 'EXPIRED', '모르는 값'].map((invite_status) => ({ invite_status }));
  const { session, state } = groupScreen(rawGroup(2, { group_id: 'g2' }), rawGroup(2, { confirmed_count: undefined, members }));
  await session.load();
  assert.equal(state().group, null);
  assert.match(state().error, /다른 일행/);
  await session.load();
  assert.equal(state().group!.confirmedCount, null);
  assert.deepEqual(state().group!.members.map((one) => one.status), ['PENDING', 'ACCEPTED', 'DECLINED', 'EXPIRED', null]);
});

test('응답 결과가 요청과 다르거나 빠지면 성공으로 보지 않고 같은 키로 다시 보낸다', async () => {
  const { sent, session, state } = responseScreen(
    { invite_status: 'DECLINED' }, {}, { status: 'ACCEPTED' }, { invite_status: 'PENDING' }, { invite_status: 'ACCEPTED' },
    { invite_status: 'ACCEPTED', group_id: 'g1' }, { invite_status: 'ACCEPTED', group_id: ' ', participant_id: 'p2' },
    { invite_status: 'ACCEPTED', group_id: 'g1', participant_id: 'p2' });
  const body = acceptBody(READY, { pool: true, mixed: false });
  for (let i = 0; i < 7; i++) {
    await session.respond('i1', body);
    assert.deepEqual([state().result, state().isClosed], [null, false]);
    assert.match(state().error, /확인하지 못했어요/);
  }
  await session.respond('i1', body);
  assert.equal(state().result, 'ACCEPTED');
  assert.deepEqual(new Set(sent.map((one) => one.key)), new Set(['k1']));
});

test('초대 답에 다른 일행이 적혀 있으면 번호를 보여 주지 않고 같은 키로 다시 보낸다', async () => {
  for (const group_id of ['g2', '', null, 7]) {
    const { sent, session, state } = groupScreen(
      { ...rawInvitation, group_id }, { ...rawInvitation, group_id: 'g1' }, rawGroup(1), rawInvitation, rawGroup(1));
    await session.invite();
    assert.deepEqual([state().invitation, state().isSending, sent.length], [null, false, 1], String(group_id));
    assert.match(state().error, /확인하지 못했어요/);
    for (let i = 0; i < 2; i++) { // 맞는 일행이 적힌 답도, 일행이 없는 답도 성공이다
      await session.invite();
      assert.deepEqual([state().invitation!.invitationId, state().error], ['i1', '']);
    }
    assert.deepEqual(sent.filter((one) => one.method === 'POST').map((one) => one.key), ['k1', 'k1', 'k2']);
  }
});

test('응답 결과에 다른 초대가 적혀 있으면 성공으로 보지 않고 같은 키로 다시 보낸다', async () => {
  for (const invitation_id of ['i2', '', null, 7]) {
    const { sent, session, state } = responseScreen({ invite_status: 'DECLINED', invitation_id }, { invite_status: 'DECLINED', invitation_id: 'i1' });
    await session.respond('i1', { decision: 'DECLINED' });
    assert.deepEqual([state().result, state().isClosed, state().isSending], [null, false, false], String(invitation_id));
    assert.match(state().error, /확인하지 못했어요/);
    await session.respond('i1', { decision: 'DECLINED' });
    assert.deepEqual([state().result, state().error], ['DECLINED', '']);
    assert.deepEqual(sent.map((one) => one.key), ['k1', 'k1']);
  }
});

test('목록 조회가 실패한 직후 어느 순간에 다시 읽어도 성공하면 옛 오류를 남기지 않는다', async () => {
  for (const status of [403, 500]) {
    for (const moment of MOMENTS) {
      const slow = held<unknown>();
      const { session, state } = groupScreen(slow.answer, rawGroup(2));
      const late = session.load();
      slow.release(fail(status, 'OLD'));
      await passMoments(moment);
      await session.load();
      await late;
      assert.deepEqual([state().group!.confirmedCount, state().error, state().isLoading], [2, '', false], String(moment));
    }
  }
});

test('확인한 값은 받은 초대에만 쓰고 다른 초대에는 쓰지 않는다', () => {
  assert.equal(readinessFor('i1', ' i1 ', READY), READY);
  for (const [given, target] of [['i1', 'i2'], ['i1', ''], ['', 'i2'], ['', '']]) assert.equal(readinessFor(given, target, READY), NOT_READY);
});

// ---- 실제 서버의 답에 맞춘 화면

const PLACE = { name: '나역', address: '서울 나로 2', lat: 37.5, lng: 127 };
const GROUP: GroupBody = { mode: 'PARTY_ONLY', origin: PLACE, dropoff: PLACE };
const MINE = { groupId: 'g1', participantId: 'p1' };
const rawCreated = { group_id: 'g1', mode: 'PARTY_ONLY', members: [{ participant_id: 'p1', role: 'REPRESENTATIVE', invite_status: 'ACCEPTED' }] };
const rawMember = (n: number, changes = {}) => ({
  participant_id: `p${n}`, role: n === 1 ? 'REPRESENTATIVE' : 'MEMBER', invite_status: 'ACCEPTED', display_name: `회원${n}`, is_phone_verified: true, dropoff: null, ...changes,
});
const rawRoster = (...members: object[]) => ({ group_id: 'g1', confirmed_count: members.length, members });
const rawRemoved = (n: number) => ({ participant_id: `p${n}`, invite_status: 'CANCELED', confirmed_count: 1 });
const rawAccepted = { participant_id: 'p2', group_id: 'g1', invite_status: 'ACCEPTED', replied_at: '2026-12-29T00:00:00Z' };

function partyScreen(answers: unknown[], memory = newMemory(), keys = newKeys()) {
  const { api, sent } = serverFor(() => memory.mine, answers);
  let state: PartyState | undefined;
  const session = createPartySession(api, memory, keys, (next) => (state = next));
  const leave = session.enter();
  return { api, sent, memory, session, leave, state: () => state! };
}

test('다섯 API를 서버의 주소와 본문으로 부른다', async () => {
  const { api, sent } = server(rawCreated, rawRoster(rawMember(1)), rawRemoved(2), rawAccepted);
  const body = acceptBody(READY, { pool: true, mixed: false });
  assert.deepEqual(await api.create(GROUP, 'a'), MINE);
  await api.roster(MINE);
  await api.remove('g/1', 'p2');
  assert.deepEqual(await api.answer('i/1', body, 'b'), { decision: 'ACCEPTED', mine: { groupId: 'g1', participantId: 'p2' } });
  assert.deepEqual(sent, [
    { method: 'POST', path: '/customer/groups', body: GROUP, key: 'a' },
    { method: 'GET', path: '/customer/groups/g1/members', body: undefined, key: undefined },
    { method: 'DELETE', path: '/customer/groups/g%2F1/members/p2', body: undefined, key: undefined },
    { method: 'POST', path: '/customer/invitations/i%2F1/responses', body, key: 'b' },
  ]);
});

test('구성원은 내 하차지만 읽고, 대표인지와 이용할 수 없는 계정을 구분한다', async () => {
  const secret = { name: '남의 집', address: '서울 비밀로 3' };
  const { api } = server(rawRoster(
    rawMember(1, { dropoff: PLACE }), rawMember(2, { dropoff: secret, phone: '01000000000' }), rawMember(3, { display_name: null }), rawMember(4, { invite_status: 'EXPIRED', display_name: null })));
  const roster = await api.roster(MINE);
  assert.equal(roster.isRepresentative, true);
  assert.deepEqual(roster.members.map((one) => [one.participantId, one.name, one.status, one.isRepresentative, one.isMe, one.dropoffName]), [
    ['p1', '회원1', 'ACCEPTED', true, true, '나역'], ['p2', '회원2', 'ACCEPTED', false, false, null],
    ['p3', null, 'ACCEPTED', false, false, null], ['p4', null, 'EXPIRED', false, false, null]]);
  assert.doesNotMatch(JSON.stringify(roster), /비밀로|남의 집|0100/);
});

test('읽을 수 없는 답은 저장됐다고 하지 않는다', async () => {
  for (const raw of [null, {}, { ...rawCreated, group_id: '' }, { ...rawCreated, members: [] }, { ...rawCreated, members: [{ role: 'REPRESENTATIVE' }] }]) {
    await assert.rejects(server(raw).api.create(GROUP, 'a'), /확인하지 못했어요/);
  }
  for (const raw of [rawRoster(rawMember(2)), rawRoster(rawMember(1), rawMember(2, { invite_status: '모름' })), { ...rawRoster(rawMember(1)), group_id: 'g2' }]) {
    await assert.rejects(server(raw).api.roster(MINE));
  }
  for (const raw of [{}, rawRemoved(3), { ...rawRemoved(2), invite_status: 'ACCEPTED' }]) await assert.rejects(server(raw).api.remove('g1', 'p2'), /확인하지 못했어요/);
});

const rawDetail = {
  invitation_id: 'i1', invite_status: 'PENDING', inviter_name: '김*', mode: 'EXTERNAL_POOL', origin: PLACE,
  ready_at: '2026-12-30T00:00:00Z', expires_at: '2026-12-29T10:00:00Z',
};

test('초대 내용은 마지막에 확인한 번호의 것만 보여 준다', async () => {
  const slow = held<unknown>();
  const { api, sent } = server(slow.answer, { ...rawDetail, invitation_id: 'i2' }, rawDetail, fail(410, 'INVITATION_CLOSED'), slow.answer);
  let state: DetailState | undefined;
  const reading = createDetailSession(api, (next) => (state = next));
  const late = reading.load('i1');
  await reading.load('i2');
  slow.release(rawDetail);
  await late;
  assert.deepEqual([state!.detail!.invitationId, state!.detail!.inviterName, state!.detail!.mode, state!.isLoading], ['i2', '김*', 'EXTERNAL_POOL', false]);
  await reading.load('i3'); // 다른 초대의 답
  assert.deepEqual([state!.detail, state!.isLoading], [null, false]);
  assert.match(state!.error, /확인할 수 없어요/);
  await reading.load('i1');
  assert.deepEqual(state, { detail: null, isLoading: false, error: '안내 INVITATION_CLOSED' });
  const dropped = reading.load('i1');
  reading.clear();
  await dropped;
  assert.deepEqual(state, { detail: null, isLoading: false, error: '' });
  assert.equal(sent[0].path, '/customer/invitations/i1');
});

test('자격은 서버가 준 값으로만 확인됨이라고 한다', async () => {
  const { api } = server({ phone_verified: true, identity_verified: 'true' }, {}, { items: [{ method_id: 'pm1', card_company: '국민', last_four: '1234' }, { card_company: '신한' }] });
  assert.deepEqual(await api.eligibility(), {
    isPhoneVerified: true, isIdentityVerified: false, isLocationAgreed: false, cards: [{ methodId: 'pm1', label: '국민 1234' }],
  });
  await assert.rejects(server({ phone_verified: true }, network(), { items: [] }).api.eligibility());
});

test('일행을 만들면 내 참여를 기억하고 목록을 읽는다. 목록만 실패하면 나눠서 알린다', async () => {
  const { sent, memory, session, state } = partyScreen([rawCreated, network(), rawRoster(rawMember(1))]);
  await session.create(GROUP);
  assert.deepEqual([memory.mine, state().mine, state().roster, state().isSending], [MINE, MINE, null, false]);
  assert.match(state().error, /일행은 만들었지만.*안내 NETWORK/);
  await session.load();
  assert.deepEqual([state().roster!.confirmedCount, state().error], [1, '']);
  assert.equal(memory.keys.size, 0);
  assert.equal(sent.filter((one) => one.method === 'POST').length, 1);
});

test('화면을 새로 만들어도 결과를 모르는 만들기는 같은 키로, 본문이 바뀌면 다른 키로 보낸다', async () => {
  const memory = newMemory();
  const keys = newKeys();
  const first = partyScreen([network()], memory, keys);
  await first.session.create(GROUP);
  assert.equal(first.state().error, '안내 NETWORK');
  first.leave();
  const second = partyScreen([network(), rawCreated, rawRoster(rawMember(1))], memory, keys);
  await second.session.create({ ...GROUP, mode: 'EXTERNAL_POOL' });
  await second.session.create(GROUP);
  assert.deepEqual([...first.sent, ...second.sent].filter((one) => one.method === 'POST').map((one) => one.key), ['k1', 'k2', 'k1']);
  assert.deepEqual(partyScreen([], memory).state().mine, MINE);
});

test('화면을 떠난 뒤 끝난 만들기도 기억하고, 나간 뒤 같은 일행을 만들면 새 키를 쓴다', async () => {
  const memory = newMemory();
  const keys = newKeys();
  const saving = held<unknown>();
  const first = partyScreen([saving.answer], memory, keys);
  const late = first.session.create(GROUP);
  first.leave();
  saving.release(rawCreated);
  await late;
  assert.deepEqual([memory.mine, memory.keys.size, first.sent.length], [MINE, 0, 1]);

  const again = partyScreen([rawRoster(rawMember(1)), rawRemoved(1), { ...rawCreated, group_id: 'g2' }, { ...rawRoster(rawMember(1)), group_id: 'g2' }], memory, keys);
  await again.session.load();
  await again.session.remove('p1');
  assert.deepEqual([memory.mine, again.state().mine, again.state().roster, again.state().notice], [null, null, null, '일행에서 나왔어요.']);
  await again.session.create(GROUP);
  assert.equal(memory.mine!.groupId, 'g2');
  assert.deepEqual([first.sent[0].key, again.sent[2].path, again.sent[2].key !== 'k1'], ['k1', '/customer/groups', true]);
});

test('만드는 동안 화면을 떠났다가 돌아오면 저장된 일행을 다시 읽는다', async () => {
  const saving = held<unknown>();
  const { session, leave, state } = partyScreen([saving.answer, rawRoster(rawMember(1))]);
  const late = session.create(GROUP);
  leave();
  session.enter();
  assert.equal(state().isSending, true);
  saving.release(rawCreated);
  await late;
  assert.deepEqual([state().mine, state().roster!.confirmedCount, state().isSending], [MINE, 1, false]);
});

test('로그인이 바뀌면 키와 참여를 버리고, 앞 로그인의 늦은 답은 새 계정에 쓰지 않는다', async () => {
  const memories = createMemories();
  const before = memories(1);
  const saving = held<unknown>();
  const old = partyScreen([saving.answer], before);
  const late = old.session.create(GROUP);
  assert.equal(memories(1), before);
  const after = memories(2);
  old.leave();
  saving.release(rawCreated);
  await late;
  assert.deepEqual([after.mine, after.keys.size], [null, 0]);
  assert.equal(partyScreen([], after).state().mine, null);
  assert.notEqual(memories(1), before);
});

test('로그인이 바뀌는 즉시 앞 기억의 참여, 키, 미확정 응답을 비우고, 토큰만 갱신하면 그대로 둔다', () => {
  const memories = createMemories();
  const before = memories(1);
  before.mine = MINE;
  before.keys.set('이름', 'k1');
  before.unsure.set('이름', { invitationId: 'i1', body: { decision: 'DECLINED' } });
  assert.equal(memories(1), before);
  assert.deepEqual([before.mine, before.keys.size, before.unsure.size], [MINE, 1, 1]);
  memories(2);
  assert.deepEqual([before.mine, before.keys.size, before.unsure.size], [null, 0, 0]);
});

// 공용 로그인의 실제 알림에 invitations.tsx와 같은 방법으로 연결한다. 서버는 a1 토큰만 만료됐다고 답한다
async function signedIn() {
  const tokens = (n: number) => ({ access_token: `a${n}`, refresh_token: `r${n}` });
  const account = createApi({
    app: 'customer', baseUrl: 'http://api', store: { read: async () => null, write: async () => {} },
    fetch: async (url, init) => {
      if (String(url).endsWith('/auth/tokens')) return new Response(JSON.stringify({ data: tokens(2) }));
      const isOld = (init!.headers as Record<string, string>).Authorization === 'Bearer a1';
      return new Response(JSON.stringify(isOld ? { error: 'UNAUTHORIZED', message: '만료' } : { data: 'ok' }), { status: isOld ? 401 : 200 });
    },
  });
  const memories = createMemories(account.getSession);
  account.subscribe(() => void memories(account.getSession()));
  await account.setTokens(tokens(1));
  const session = account.getSession();
  return { account, memories, session, tokens };
}
const leftIn = (memory: ReturnType<typeof newMemory>) => [memory.mine, memory.keys.size, memory.unsure.size, memory.isLive()];

test('로그인이 바뀌었다는 알림이 오면 기본과 모든 계정의 기억을 바로 비우고, 토큰만 갱신하면 그대로 둔다', async () => {
  const { account, memories, session, tokens } = await signedIn();
  const all = ['a', 'b', 'c'].map((accountId) => memories(session, accountId));
  assert.equal(all[0], memories(session)); // 처음 온 계정은 기본 기억을 함께 쓴다
  assert.equal(new Set(all).size, 3);
  for (const memory of all) {
    memory.mine = MINE;
    memory.keys.set('이름', 'k1');
    memory.unsure.set('이름', { invitationId: 'i1', body: { decision: 'DECLINED' } });
  }
  assert.equal(await account.request('GET', '/x'), 'ok');
  assert.deepEqual([account.getTokens(), account.getSession()], [tokens(2), session]);
  assert.deepEqual(['a', 'b', 'c'].map((accountId, i) => memories(session, accountId) === all[i]), [true, true, true]);
  for (const memory of all) assert.deepEqual(leftIn(memory), [MINE, 1, 1, true]);

  const leaving = account.setTokens(null);
  for (const memory of all) assert.deepEqual(leftIn(memory), [null, 0, 0, false]); // 저장소에 쓰기를 기다리지 않는다
  await leaving;
});

test('지난 로그인으로 기억을 찾아도 지금 로그인의 기억을 비우지 않고, 같은 계정으로 다시 로그인해도 앞의 기억을 쓰지 않는다', async () => {
  const { account, memories, session, tokens } = await signedIn();
  memories(session, 'a');
  const before = memories(session, 'b');
  await account.setTokens(null);
  await account.setTokens(tokens(3));
  memories(account.getSession(), 'a');
  const now = memories(account.getSession(), 'b');
  now.mine = MINE;
  const stale = memories(session, 'b');
  assert.notEqual(now, before);
  assert.deepEqual([leftIn(stale), leftIn(now)], [[null, 0, 0, false], [MINE, 0, 0, true]]);
  assert.equal(memories(account.getSession(), 'b'), now);
});

test('답이 온 뒤 어느 순간에 로그인이 바뀌어도 기본과 두 번째 계정의 기억과 화면을 다시 채우지 않고 새로 보내지 않는다', async () => {
  const accept = acceptBody(READY, { pool: true, mixed: false });
  for (const accountId of ['a', 'b']) {
    for (const isCreating of [true, false]) {
      for (const answer of [isCreating ? rawCreated : rawAccepted, fail(409, 'X'), network()]) {
        for (const moment of MOMENTS) {
          const { account, memories, session } = await signedIn();
          memories(session, 'a');
          const memory = memories(session, accountId);
          const saving = held<unknown>();
          const { api, sent } = server(saving.answer, rawRoster(rawMember(1)));
          const seen: unknown[] = [];
          const show = (state: unknown) => void seen.push(state);
          const party = createPartySession(api, memory, newKeys(), show);
          const response = createResponseSession(api, newKeys(), show, memory);
          (isCreating ? party : response).enter();
          const send = () => (isCreating ? party.create(GROUP) : response.respond('i1', accept));
          const name = JSON.stringify([accountId, isCreating, moment]);

          const late = send();
          assert.deepEqual(leftIn(memory), [null, 1, isCreating ? 0 : 1, true], name);
          saving.release(answer);
          await passMoments(moment);
          const before = [seen.length, sent.length];
          void account.setTokens(null);
          await late;
          assert.deepEqual([leftIn(memory), seen.length, sent.length], [[null, 0, 0, false], ...before], name);

          await send(); // 버린 화면에서 다시 눌러도 보내지 않고 기억에도 남기지 않는다
          await party.load();
          assert.deepEqual([leftIn(memory), seen.length, sent.length], [[null, 0, 0, false], ...before], name);
        }
      }
    }
  }
});

test('로그인이 바뀌면 늦게 온 초대 내용과 자격을 성공도 실패도 알리지 않고, 새로 묻지 않는다', async () => {
  for (const answer of [rawDetail, network()]) {
    const { account, memories, session } = await signedIn();
    memories(session, 'a');
    const memory = memories(session, 'b');
    const slow = held<unknown>();
    const { api, sent } = server(slow.answer, slow.answer, slow.answer, slow.answer); // 초대 내용 하나와 자격 셋
    const seen: DetailState[] = [];
    const reading = createDetailSession(api, (state) => seen.push(state), memory.isLive);
    const detail = reading.load('i1');
    const eligibility = readEligibility(api, memory);
    void account.setTokens(null);
    slow.release(answer);
    await detail;
    assert.equal(await eligibility, null);
    await reading.load('i1');
    assert.equal(await readEligibility(api, memory), null);
    assert.deepEqual([seen, sent.length], [[{ detail: null, isLoading: true, error: '' }], 4]);
  }
  const live = await readEligibility(server({ phone_verified: true }, {}, { items: [] }).api, newMemory());
  assert.equal(live!.isPhoneVerified, true);
  await assert.rejects(readEligibility(server(network(), network(), network()).api, newMemory()), /NETWORK/);
});

test('같은 로그인의 두 번째 계정도 화면에 돌아오거나 새로 열면 미확정 응답이 남고, 누를 때만 같은 키로 다시 보낸다', async () => {
  const { memories, session } = await signedIn();
  const other = memories(session, 'a');
  const keys = newKeys();
  const { api, sent } = server(network(), rawAccepted);
  const body = acceptBody(READY, { pool: true, mixed: false });
  const first = createResponseSession(api, keys, () => {}, memories(session, 'b'));
  const leave = first.enter();
  await first.respond('i1', body);
  leave();
  first.enter()();
  await tick();

  const memory = memories(session, 'b');
  assert.deepEqual([unsureAnswer(memory, 'i1'), unsureAnswer(other, 'i1'), sent.length], [body, null, 1]);
  let state: ResponseState | undefined;
  const second = createResponseSession(api, keys, (next) => (state = next), memory);
  second.enter();
  await second.respond('i1', unsureAnswer(memory, 'i1')!);
  assert.deepEqual([state!.result, sent.map((one) => one.key)], ['ACCEPTED', ['k1', 'k1']]);
  assert.deepEqual([leftIn(memory), leftIn(other)], [[{ groupId: 'g1', participantId: 'p2' }, 0, 0, true], [null, 0, 0, true]]);
});

test('제외한 뒤 목록을 다시 읽고, 목록만 실패하면 뺐다는 것은 남긴다', async () => {
  const both = rawRoster(rawMember(1), rawMember(2));
  const memory = { ...newMemory(), mine: MINE };
  const { session, state } = partyScreen([both, rawRemoved(2), network(), rawRoster(rawMember(1))], memory);
  await session.load();
  await session.remove('p2');
  assert.equal(state().notice, '일행에서 뺐어요.');
  assert.match(state().error, /뺐지만.*안내 NETWORK/);
  await session.load();
  assert.deepEqual([state().roster!.members.length, state().error], [1, '']);
});

test('제외가 거절되면 이유를 남기고 최신 목록을 읽는다. 통신이 끊기면 목록을 그대로 둔다', async () => {
  const both = rawRoster(rawMember(1), rawMember(2));
  const { sent, session, state } = partyScreen([both, network(), fail(409, 'GROUP_ALREADY_REQUESTED'), rawRoster(rawMember(1))], { ...newMemory(), mine: MINE });
  await session.load();
  await session.remove('p2');
  assert.deepEqual([state().error, state().roster!.members.length, sent.length], ['안내 NETWORK', 2, 2]);
  await session.remove('p2');
  assert.deepEqual([state().error, state().roster!.members.length], ['안내 GROUP_ALREADY_REQUESTED', 1]);
});

test('일행에서 빠졌으면 기억을 지우고, 권한이나 통신 오류로는 지우지 않는다', async () => {
  for (const [error, isKept, isShown] of [
    [fail(404, 'GROUP_NOT_FOUND'), false, false], [fail(403, 'NOT_GROUP_MEMBER'), false, false], [fail(401, 'UNAUTHORIZED'), true, false], [network(), true, true],
  ] as const) {
    const memory = { ...newMemory(), mine: MINE };
    const { session, state } = partyScreen([rawRoster(rawMember(1)), error], memory);
    await session.load();
    await session.load();
    assert.deepEqual([memory.mine !== null, state().mine !== null, state().roster !== null, state().error], [isKept, isShown, isShown, error.message]);
  }
});

test('빠르게 두 번 눌러도 만들기와 제외는 한 번만 보낸다', async () => {
  const { sent, session } = partyScreen([rawCreated, rawRoster(rawMember(1), rawMember(2)), rawRemoved(2), rawRoster(rawMember(1))]);
  await Promise.all([session.create(GROUP), session.create(GROUP)]);
  await Promise.all([session.remove('p2'), session.remove('p2')]);
  assert.deepEqual(sent.map((one) => one.method), ['POST', 'GET', 'DELETE', 'GET']);
});

test('수락하면 내 참여를 기억한다. 화면을 떠났어도 기억하고 같은 응답은 같은 키로 다시 보낸다', async () => {
  const memory = newMemory();
  const keys = newKeys();
  const saving = held<unknown>();
  const { api, sent } = server(saving.answer, rawAccepted);
  const body = acceptBody(READY, { pool: true, mixed: false });
  const open = () => {
    let state: ResponseState | undefined;
    const session = createResponseSession(api, keys, (next) => (state = next), memory);
    return { session, leave: session.enter(), state: () => state! };
  };
  const first = open();
  const late = first.session.respond('i1', body);
  first.leave();
  saving.release(rawAccepted);
  await late;
  assert.deepEqual([memory.mine, first.state().result], [{ groupId: 'g1', participantId: 'p2' }, null]);
  const second = open();
  await second.session.respond('i1', body);
  assert.deepEqual([second.state().result, sent.map((one) => one.key)], ['ACCEPTED', ['k1', 'k1']]);
});

test('거절은 내 일행을 만들지 않는다', async () => {
  const memory = newMemory();
  const { api } = server({ ...rawAccepted, invite_status: 'DECLINED' });
  const session = createResponseSession(api, newKeys(), () => {}, memory);
  session.enter();
  await session.respond('i1', { decision: 'DECLINED' });
  assert.equal(memory.mine, null);
});

test('카드를 찾지 못했다는 답에는 다른 카드로 다시 답할 수 있다', async () => {
  const { sent, session, state } = responseScreen(fail(404, 'PAYMENT_METHOD_NOT_FOUND'), rawAccepted);
  const body = acceptBody(READY, { pool: true, mixed: false });
  await session.respond('i1', body);
  assert.deepEqual([state().isClosed, state().isCardLost, state().error], [false, true, '안내 PAYMENT_METHOD_NOT_FOUND']);
  await session.respond('i1', { ...body, method_id: 'pay-2' } as typeof body);
  assert.deepEqual([state().result, state().isCardLost, sent.map((one) => one.key)], ['ACCEPTED', false, ['k1', 'k2']]);
});

test('저장된 뒤 답을 잃으면 화면을 새로 만들고 상세가 410이어도 본문과 키를 남기고, 누를 때만 다시 보낸다', async () => {
  const memory = newMemory();
  const keys = newKeys();
  const { api, sent } = server(network(), fail(410, 'INVITATION_CLOSED'), rawAccepted);
  const body = acceptBody(READY, { pool: true, mixed: false });
  const first = createResponseSession(api, keys, () => {}, memory);
  const leave = first.enter();
  await first.respond('i1', body);
  leave();

  let state: ResponseState | undefined;
  let detail: DetailState | undefined;
  const second = createResponseSession(api, keys, (next) => (state = next), memory);
  second.enter();
  await createDetailSession(api, (next) => (detail = next)).load('i1');
  assert.deepEqual([detail!.detail, detail!.error], [null, '안내 INVITATION_CLOSED']);
  assert.deepEqual([unsureAnswer(memory, 'i1'), unsureAnswer(memory, 'i2')], [body, null]);
  await tick();
  assert.equal(sent.filter((one) => one.method === 'POST').length, 1); // 저절로 다시 보내지 않는다

  await second.respond('i1', unsureAnswer(memory, 'i1')!);
  const posts = sent.filter((one) => one.method === 'POST');
  assert.deepEqual([posts[1].key, posts[1].body], [posts[0].key, posts[0].body]);
  assert.deepEqual([state!.result, memory.mine, unsureAnswer(memory, 'i1')], ['ACCEPTED', { groupId: 'g1', participantId: 'p2' }, null]);
});

test('결과를 알 수 없는 답에만 미확정 응답을 남기고, 서버가 거절했으면 지운다', async () => {
  const noIds = { invite_status: 'ACCEPTED' };
  for (const [answer, isKept] of [
    [network(), true], [fail(503, 'UNKNOWN'), true], [fail(429, 'TOO_MANY'), true], [fail(401, 'UNAUTHORIZED'), true], [noIds, true],
    [fail(409, 'GROUP_FULL'), false], [fail(410, 'INVITATION_CLOSED'), false], [fail(404, 'PAYMENT_METHOD_NOT_FOUND'), false], [rawAccepted, false],
  ] as const) {
    const memory = newMemory();
    const session = createResponseSession(server(answer).api, newKeys(), () => {}, memory);
    session.enter();
    await session.respond('i1', acceptBody(READY, { pool: true, mixed: false }));
    assert.equal(unsureAnswer(memory, 'i1') !== null, isKept, JSON.stringify(answer));
  }
});

test('수락의 결과를 모르는 채 거절을 보내 이미 응답했다고 하면 수락을 다시 보낼 수 있게 남긴다', async () => {
  const memory = newMemory();
  const { api, sent } = server(network(), fail(409, 'INVITATION_ALREADY_ANSWERED'), rawAccepted);
  const session = createResponseSession(api, newKeys(), () => {}, memory);
  session.enter();
  const body = acceptBody(READY, { pool: true, mixed: false });
  await session.respond('i1', body);
  await session.respond('i1', { decision: 'DECLINED' });
  assert.deepEqual(unsureAnswer(memory, 'i1'), body);
  await session.respond('i1', unsureAnswer(memory, 'i1')!);
  assert.deepEqual([sent.map((one) => one.key), memory.unsure.size], [['k1', 'k2', 'k1'], 0]);
});

// ---- 내 일행 다시 찾기

const ROSTER = '/customer/groups/g1/members';
const INVITE = '/customer/groups/g1/invitations';
const PHONE = '01012345678';
const FOUND = rawCurrent(MINE);
const rawCall = { call: { call_id: 'c1', status: 'REQUESTED' }, server_time: '2026-12-29T00:00:00Z' };

// 주소마다 준비한 답을 차례로 준다. 준비하지 않은 요청이 오면 실패한다
function routed(routes: Record<string, unknown[]>, memory = newMemory(), keys = newKeys()) {
  const sent: Sent[] = [];
  const request = (async (method: string, path: string, options: { body?: unknown; idempotencyKey?: string } = {}) => {
    sent.push({ method, path, body: options.body, key: options.idempotencyKey });
    const answers = routes[`${method} ${path}`];
    assert.ok(answers?.length, `준비하지 않은 요청: ${method} ${path}`);
    const answer = await answers.shift();
    if (answer instanceof Error) throw answer;
    return answer;
  }) as Request;
  const seen: PartyState[] = [];
  const session = createPartySession(createPartyApi(request), memory, keys, (next) => seen.push(next));
  const leave = session.enter();
  return { sent, seen, memory, session, leave, state: () => seen.at(-1)!, paths: () => sent.map((one) => `${one.method} ${one.path}`) };
}
// 끝까지 읽는 조회 count번의 답. 한 번에 내 일행을 처음과 마지막에 두 번 묻는다
const reads = (count: number, changes: Record<string, unknown[]> = {}) => ({
  [`GET ${CURRENT}`]: Array(count * 2).fill(FOUND), [`GET ${CURRENT_CALL}`]: Array(count).fill(null),
  [`GET ${ROSTER}`]: Array.from({ length: count }, () => rawRoster(rawMember(1), rawMember(2))), ...changes,
});

test('일행도 호출도 없다는 답을 모두 받아야 일행이 없다고 한다', async () => {
  const { session, state, paths } = routed({ [`GET ${CURRENT}`]: [null], [`GET ${CURRENT_CALL}`]: [null] });
  assert.equal(state().isChecked, false);
  await session.load();
  assert.deepEqual(paths(), [`GET ${CURRENT}`, `GET ${CURRENT_CALL}`]);
  assert.deepEqual([state().isChecked, state().mine, state().callId, state().canEdit, state().isLoading, state().error], [true, null, null, false, false, '']);
});

test('기억이 없어도 서버에서 내 일행을 찾아 목록까지 읽은 뒤에만 고칠 수 있다', async () => {
  const { memory, seen, session, state, paths } = routed(reads(1));
  await session.load();
  assert.deepEqual(paths(), [`GET ${CURRENT}`, `GET ${CURRENT_CALL}`, `GET ${ROSTER}`, `GET ${CURRENT}`]);
  assert.deepEqual([memory.mine, state().mine, state().roster!.members.length, state().canEdit, state().isChecked], [MINE, MINE, 2, true, true]);
  assert.equal(state().current!.readyAt, '2100-01-01T00:00:00Z');
  assert.ok(seen.slice(0, -1).every((one) => !one.canEdit));
});

test('목록을 읽는 사이 접수되면 일행을 닫고 한 번 다시 조회해 호출로 안내한다', async () => {
  for (const isOpened of [false, true]) { // 처음 여는 화면과 이미 목록을 보고 있던 화면
    const before = isOpened ? 1 : 0;
    const { sent, seen, memory, session, state, paths } = routed(reads(before + 1, {
      [`GET ${CURRENT}`]: [...Array(before * 2).fill(FOUND), FOUND, null, null], [`GET ${CURRENT_CALL}`]: [...Array(before).fill(null), null, rawCall],
    }));
    if (isOpened) await session.load();
    assert.equal(state().canEdit, isOpened);
    const [shown, asked] = [seen.length, sent.length];
    await session.load();
    assert.deepEqual(paths().slice(asked), [
      `GET ${CURRENT}`, `GET ${CURRENT_CALL}`, `GET ${ROSTER}`, `GET ${CURRENT}`, `GET ${CURRENT}`, `GET ${CURRENT_CALL}`,
    ]);
    assert.ok(seen.slice(shown + 1).every((one) => !one.canEdit)); // shown은 앞 오류만 지운 상태다
    assert.deepEqual(
      [state().canEdit, state().isChecked, state().isLoading, state().mine, state().current, state().roster, memory.mine], [false, true, false, null, null, null, null]);
    await session.invite(PHONE);
    await session.remove('p2');
    assert.equal(sent.length, asked + 6);
    assert.deepEqual([state().callId, state().canEdit, state().isChecked, state().error], ['c1', false, true, '']);
    assert.ok(sent.every((one) => one.method === 'GET'));
  }
});

test('다시 확인한 일행, 참여, 역할이 연달아 달라지면 편집을 닫고 수동 재시도를 기다린다', async () => {
  for (const last of [{ ...FOUND, group_id: 'g2' }, { ...FOUND, participant_id: 'p9' }, { ...FOUND, role: 'MEMBER' }]) {
    const { sent, session, state } = routed(reads(4, { [`GET ${CURRENT}`]: [FOUND, FOUND, FOUND, last, FOUND, last, FOUND, FOUND] }));
    await session.load();
    assert.equal(state().roster!.members.length, 2);
    await session.load();
    assert.deepEqual([state().canEdit, state().isChecked, state().mine, state().current, state().roster], [false, false, null, null, null], JSON.stringify(last));
    assert.match(state().error, /일행이 바뀌었어요/);
    await session.invite(PHONE);
    await session.remove('p2');
    assert.equal(sent.length, 12);
    await session.load();
    assert.deepEqual([state().canEdit, state().isChecked, state().mine, state().error], [true, true, MINE, '']);
  }
});

test('마지막 확인을 읽지 못하면 고치기를 열지 않고, 다시 읽으면 이어진다', async () => {
  for (const last of [network(), fail(500, 'X'), fail(401, 'UNAUTHORIZED'), fail(404, 'NOT_FOUND'), {}]) {
    const { sent, seen, session, state } = routed(reads(2, { [`GET ${CURRENT}`]: [FOUND, last, FOUND, FOUND] }));
    await session.load();
    assert.deepEqual([state().canEdit, state().isChecked, state().isLoading, state().roster], [false, false, false, null]);
    assert.equal(state().error, last instanceof Error ? last.message : '내 일행을 확인할 수 없어요.');
    assert.ok(seen.every((one) => !one.canEdit));
    await session.remove('p2');
    assert.equal(sent.length, 4);
    await session.load();
    assert.deepEqual([state().canEdit, state().isChecked, state().mine, state().error], [true, true, MINE, '']);
  }
});

test('마지막 확인을 기다리는 사이 앞 화면의 저장이 참여를 바꾸면 옛 목록을 열지 않고 새 참여를 남긴다', async () => {
  for (const [saved, isSaved] of [[{ groupId: 'g2', participantId: 'p2' }, false], [{ ...MINE }, true]] as const) {
    const slow = held<unknown>();
    const next = { ...FOUND, group_id: saved.groupId, participant_id: saved.participantId, role: 'MEMBER' };
    const { sent, memory, session, state } = routed(reads(1, {
      [`GET ${CURRENT}`]: [FOUND, slow.answer, next, next],
      [`GET ${CURRENT_CALL}`]: [null, null],
      'GET /customer/groups/g2/members': [{ ...rawRoster(rawMember(2)), group_id: 'g2' }],
    }));
    const late = session.load();
    await tick();
    assert.deepEqual([sent.length, state().canEdit, state().roster], [4, false, null]);
    memory.mine = saved;
    slow.release(FOUND);
    await late;
    assert.deepEqual([memory.mine, state().mine, state().canEdit, sent.length], [saved, saved, true, isSaved ? 4 : 8]);
  }
});

test('초대를 저장한 뒤 다시 읽는 사이 일행이 바뀌면 저장된 것은 알리고 고치기는 닫는다', async () => {
  const { sent, session, state } = routed(reads(2, {
    [`GET ${CURRENT}`]: [FOUND, FOUND, FOUND, FOUND, null, null], [`GET ${CURRENT_CALL}`]: [null, null, rawCall],
    [`POST ${INVITE}`]: [rawInvitation],
  }));
  await session.load();
  await session.invite(PHONE);
  assert.deepEqual([state().canEdit, state().roster, state().invitation, state().isSending, state().notice], [false, null, null, false, '초대를 만들었어요.']);
  assert.equal(state().callId, 'c1');
  assert.equal(sent.filter((one) => one.method === 'POST').length, 1);
});

test('같은 계정으로 다시 로그인하면 앞 기억 없이 서버에서 다시 찾는다', async () => {
  const { account, memories, session, tokens } = await signedIn();
  const before = memories(session);
  await routed(reads(1), before).session.load();
  assert.deepEqual(before.mine, MINE);
  await account.setTokens(null);
  await account.setTokens(tokens(3));
  const after = memories(account.getSession());
  assert.deepEqual([leftIn(before), leftIn(after)], [[null, 0, 0, false], [null, 0, 0, true]]);
  await routed(reads(1), after).session.load();
  assert.deepEqual([before.mine, after.mine], [null, MINE]);
});

test('진행 중인 호출이 있으면 일행을 읽거나 고치지 않고 그 호출로 안내한다', async () => {
  for (const found of [null, FOUND]) { // 두 조회 사이에 접수됐으면 앞의 답에는 아직 일행이 있다
    const { memory, session, state, paths } = routed({ [`GET ${CURRENT}`]: [found], [`GET ${CURRENT_CALL}`]: [rawCall] }, { ...newMemory(), mine: MINE });
    await session.load();
    assert.deepEqual([state().callId, state().mine, state().roster, state().canEdit, memory.mine], ['c1', null, null, false, null]);
    await session.remove('p1');
    await session.invite(PHONE);
    assert.equal(paths().length, 2);
  }
});

test('호출을 보다가 재확인하면 새 응답 전과 최종 401 뒤에는 이전 호출로 이동할 수 없다', async () => {
  const expired = held<unknown>();
  const { session, state } = routed({ [`GET ${CURRENT}`]: [null, expired.answer], [`GET ${CURRENT_CALL}`]: [rawCall] });
  await session.load();
  assert.equal(session.callToOpen(), 'c1');
  const pending = session.load();
  await tick();
  assert.equal(session.callToOpen(), null);
  expired.release(fail(401, 'UNAUTHORIZED'));
  await pending;
  assert.deepEqual([session.callToOpen(), state().callId, state().isChecked, state().canEdit, state().error], [null, null, false, false, '안내 UNAUTHORIZED']);
});

test('하나라도 읽지 못하면 일행이 없다고 하지 않고, 다시 읽으면 이어진다', async () => {
  for (const path of [CURRENT, CURRENT_CALL, ROSTER]) {
    for (const error of [network(), fail(500, 'X'), fail(401, 'UNAUTHORIZED'), fail(404, 'NOT_FOUND')]) {
      const routes = reads(3);
      routes[`GET ${path}`].unshift(error);
      const { session, state } = routed(routes);
      await session.load();
      assert.deepEqual([state().isChecked, state().canEdit, state().isLoading, state().error], [false, false, false, error.message], path);
      await session.remove('p2');
      await session.load();
      assert.deepEqual([state().isChecked, state().canEdit, state().mine, state().error], [true, true, MINE, ''], path);
    }
  }
});

test('읽을 수 없는 답도 일행이나 호출이 없다는 답으로 보지 않는다', async () => {
  const bad = [undefined, {}, { ...FOUND, group_id: '' }, { ...FOUND, participant_id: null }, { ...FOUND, role: '모름' }, { ...FOUND, mode: 'SOLO' },
    { ...FOUND, ready_at: '언젠가' }, { ...FOUND, ready_at: undefined }];
  for (const answer of bad) {
    const { session, state } = routed({ [`GET ${CURRENT}`]: [answer] });
    await session.load();
    assert.deepEqual([state().isChecked, state().error], [false, '내 일행을 확인할 수 없어요.'], JSON.stringify(answer));
  }
  for (const answer of [undefined, {}, { call: null }, { call: { call_id: ' ' } }]) {
    const { session, state } = routed({ [`GET ${CURRENT}`]: [null], [`GET ${CURRENT_CALL}`]: [answer] });
    await session.load();
    assert.deepEqual([state().isChecked, state().callId], [false, null], JSON.stringify(answer));
    assert.match(state().error, /호출이 있는지 확인할 수 없어요/);
  }
});

test('목록의 내 역할이 앞의 답과 다르면 고칠 수 없다', async () => {
  const inconsistent = rawRoster(rawMember(1, { role: 'MEMBER' }));
  const { session, state } = routed(reads(2, { [`GET ${ROSTER}`]: [inconsistent, inconsistent] }));
  await session.load();
  assert.equal(state().canEdit, false);
  assert.match(state().error, /일행이 바뀌었어요/);
});

test('수락한 대표가 둘이면 목록은 보여 주고 초대와 제외는 보내지 않는다', async () => {
  const { sent, session, state } = routed(reads(1, { [`GET ${ROSTER}`]: [rawRoster(rawMember(1), rawMember(2, { role: 'REPRESENTATIVE' }))] }));
  await session.load();
  assert.deepEqual([state().roster?.members.length, state().roster?.canManage, state().canEdit], [2, false, false]);
  await session.invite(PHONE);
  await session.remove('p2');
  await session.remove('p1');
  assert.ok(sent.every(({ method }) => method === 'GET'));
});

test('대표 권한 오류 뒤 목록에서 다른 대표가 보이지 않아도 화면을 다시 열면 편집이 닫혀 있다', async () => {
  const { sent, memory, leave, session, state } = routed(reads(2, {
    [`GET ${CURRENT}`]: Array(5).fill(FOUND),
    [`POST ${INVITE}`]: [fail(403, 'NOT_GROUP_REPRESENTATIVE')],
  }));
  await session.load();
  assert.equal(state().canEdit, true);
  await session.invite(PHONE);
  assert.deepEqual([state().roster?.canManage, state().canEdit, state().invitation], [false, false, null]);
  leave();
  const next = routed(reads(1), memory);
  await next.session.load();
  await next.session.invite(PHONE);
  await next.session.remove('p2');
  assert.equal([...sent, ...next.sent].filter(({ method }) => method !== 'GET').length, 1);
});

test('닫은 화면의 대표 거절은 그 전이나 뒤에 다시 연 같은 일행의 편집을 닫는다', async () => {
  const remove = `${ROSTER}/p2`;
  for (const act of ['invite', 'remove'] as const) {
    for (const opensBeforeAnswer of [false, true]) {
      const response = held<unknown>();
      const old = routed(reads(1, {
        [`GET ${CURRENT}`]: [FOUND, FOUND, FOUND],
        [act === 'invite' ? `POST ${INVITE}` : `DELETE ${remove}`]: [response.answer],
      }));
      await old.session.load();
      const pending = act === 'invite' ? old.session.invite(PHONE) : old.session.remove('p2');
      await tick();
      assert.equal(old.sent.at(-1)?.method, act === 'invite' ? 'POST' : 'DELETE');
      old.leave();

      let next;
      if (opensBeforeAnswer) {
        next = routed(reads(1), old.memory);
        await next.session.load();
        assert.equal(next.state().canEdit, true);
      }
      response.release(fail(403, 'NOT_GROUP_REPRESENTATIVE'));
      await pending;
      if (!next) {
        next = routed(reads(1), old.memory);
        await next.session.load();
      }
      assert.deepEqual([next.state().canEdit, next.state().roster?.canManage], [false, false], act);
      await next.session.invite(PHONE);
      await next.session.remove('p2');
      assert.ok(next.sent.every(({ method }) => method === 'GET'));
    }
  }
});

test('닫은 화면의 대표 거절은 다음 로그인의 같은 참여자에게 이어지지 않는다', async () => {
  const response = held<unknown>();
  const memories = createMemories();
  const memory = memories(1);
  const old = routed(reads(1, { [`GET ${CURRENT}`]: [FOUND, FOUND, FOUND], [`POST ${INVITE}`]: [response.answer] }), memory);
  await old.session.load();
  const pending = old.session.invite(PHONE);
  await tick();
  old.leave();
  const next = routed(reads(1), memories(2));
  await next.session.load();
  response.release(fail(403, 'NOT_GROUP_REPRESENTATIVE'));
  await pending;
  assert.equal(memory.deniedRepresentatives.size, 0);
  assert.deepEqual([next.state().canEdit, next.state().roster?.canManage], [true, true]);
});

test('고치기 직전에 일행, 참여, 역할이 달라졌으면 보내지 않고 다시 읽는다', async () => {
  for (const now of [null, { ...FOUND, group_id: 'g2' }, { ...FOUND, participant_id: 'p9' }, { ...FOUND, role: 'MEMBER' }]) {
    for (const act of ['invite', 'remove'] as const) {
      const routes = { [`GET ${CURRENT}`]: [FOUND, FOUND, now, null], [`GET ${CURRENT_CALL}`]: [null, rawCall], [`GET ${ROSTER}`]: [rawRoster(rawMember(1), rawMember(2))] };
      const { sent, session, state } = routed(routes);
      await session.load();
      await (act === 'invite' ? session.invite(PHONE) : session.remove('p2'));
      assert.ok(sent.every((one) => one.method === 'GET'), JSON.stringify([act, now]));
      assert.deepEqual([state().callId, state().canEdit, state().isSending], ['c1', false, false]);
      assert.match(state().error, /일행이 바뀌었어요/);
    }
  }
});

test('접수했거나 권한이 없다는 답이면 고치기를 닫고 서버에서 다시 찾는다', async () => {
  for (const error of [fail(409, 'GROUP_ALREADY_REQUESTED'), fail(403, 'NOT_GROUP_REPRESENTATIVE'), fail(404, 'GROUP_NOT_FOUND')]) {
    const slow = held<unknown>();
    const routes = reads(1, { [`GET ${CURRENT}`]: [FOUND, FOUND, FOUND, slow.answer], [`GET ${CURRENT_CALL}`]: [null, rawCall], [`POST ${INVITE}`]: [error] });
    const { session, state } = routed(routes);
    await session.load();
    const inviting = session.invite(PHONE);
    await tick();
    assert.deepEqual([state().canEdit, state().isLoading, state().error], [false, true, error.message]); // 다시 읽는 동안에도 닫혀 있다
    slow.release(null);
    await inviting;
    assert.deepEqual([state().callId, state().roster, state().error], ['c1', null, error.message]);
  }
});

test('찾는 동안 로그인이 바뀌면 어느 단계의 답도 기억과 화면에 쓰지 않고 다음 조회를 보내지 않는다', async () => {
  for (const [i, path] of [CURRENT, CURRENT_CALL, ROSTER, CURRENT].entries()) {
    for (const isFailed of [false, true]) {
      const { account, memories, session: login, tokens } = await signedIn();
      const memory = memories(login);
      const slow = held<unknown>();
      const routes = reads(1);
      const answer = routes[`GET ${path}`][0];
      routes[`GET ${path}`] = i === 3 ? [FOUND, slow.answer] : [slow.answer]; // 넷째는 마지막 확인이다
      const { sent, seen, session } = routed(routes, memory);
      const late = session.load();
      await tick();
      await account.setTokens(null);
      await account.setTokens(tokens(3));
      const next = memories(account.getSession());
      const before = seen.length;
      slow.release(isFailed ? network() : answer);
      await late;
      assert.deepEqual([leftIn(memory), leftIn(next), seen.length, sent.length], [[null, 0, 0, false], [null, 0, 0, true], before, i + 1], path);
    }
  }
});

test('고치기 직전 확인을 기다리는 사이 로그인이 바뀌면 보내지 않는다', async () => {
  const { account, memories, session: login } = await signedIn();
  const slow = held<unknown>();
  const { sent, session } = routed(reads(1, { [`GET ${CURRENT}`]: [FOUND, FOUND, slow.answer] }), memories(login));
  await session.load();
  const late = session.invite(PHONE);
  await tick();
  await account.setTokens(null);
  slow.release(FOUND);
  await late;
  assert.ok(sent.every((one) => one.method === 'GET'));
});

test('늦게 온 앞 조회가 뒤 조회의 결과를 되돌리지 않는다', async () => {
  const slow = held<unknown>();
  const { memory, session, state } = routed(reads(1, { [`GET ${CURRENT}`]: [slow.answer, FOUND, FOUND] }));
  const late = session.load();
  await session.load();
  slow.release(null);
  await late;
  assert.deepEqual([memory.mine, state().mine, state().canEdit], [MINE, MINE, true]);
});

test('찾는 사이 앞 화면의 만들기가 저장되면 일행이 없다는 옛 답을 쓰지 않는다', async () => {
  const memory = newMemory();
  const slow = held<unknown>();
  const { session, state } = routed(reads(1, { [`GET ${CURRENT}`]: [null, FOUND, FOUND], [`GET ${CURRENT_CALL}`]: [slow.answer, null] }), memory);
  const late = session.load();
  await tick();
  memory.mine = MINE;
  slow.release(null);
  await late;
  assert.deepEqual([memory.mine, state().roster!.members.length], [MINE, 2]);
});

const TIMED: GroupBody = { ...GROUP, ready_at: '2100-01-01T00:00:00Z' };
const phoneInvitation = (number: number) => ({ ...rawInvitation, invitation_id: `inv_p${number}` });
const pendingRoster = (number: number) => rawRoster(rawMember(1), rawMember(number, {
  participant_id: `ptc_p${number}`, invite_status: 'PENDING', display_name: null,
}));

test('결과를 모르는 만들기는 처음 시각과 본문을 남기고, 누를 때만 같은 키로 다시 보낸다', async () => {
  const memory = newMemory();
  const keys = newKeys();
  const first = routed({ 'POST /customer/groups': [network()] }, memory, keys);
  await first.session.create(TIMED);
  first.leave();
  assert.deepEqual(memory.creating, TIMED);
  const second = routed(reads(0, {
    [`GET ${CURRENT}`]: [null, FOUND, FOUND], [`GET ${CURRENT_CALL}`]: [null, null], [`GET ${ROSTER}`]: [rawRoster(rawMember(1))], 'POST /customer/groups': [rawCreated],
  }), memory, keys);
  await second.session.load();
  await tick();
  assert.ok(second.sent.every((one) => one.method === 'GET')); // 저절로 다시 보내지 않는다
  await second.session.create(memory.creating!);
  const posts = [...first.sent, ...second.sent].filter((one) => one.method === 'POST');
  assert.deepEqual(posts.map((one) => [one.key, one.body]), [['k1', TIMED], ['k1', TIMED]]);
  assert.deepEqual([memory.creating, memory.keys.size, memory.mine], [null, 0, MINE]);
});

test('결과를 모르던 만들기가 서버에서 찾은 일행이면 잊고, 끝낸 뒤 같은 내용은 새 키로 만든다', async () => {
  const { sent, memory, session } = routed({
    'POST /customer/groups': [network(), rawCreated], [`GET ${CURRENT}`]: [FOUND, FOUND, FOUND, null, FOUND, FOUND], [`GET ${CURRENT_CALL}`]: [null, null, null],
    [`GET ${ROSTER}`]: [rawRoster(rawMember(1)), rawRoster(rawMember(1))], 'DELETE /customer/groups/g1/members/p1': [rawRemoved(1)],
  });
  await session.create(TIMED);
  await session.load();
  assert.deepEqual([memory.creating, memory.keys.size, memory.mine], [null, 0, MINE]);
  await session.remove('p1');
  await session.create(TIMED);
  const [first, second] = sent.filter((one) => one.method === 'POST');
  assert.notEqual(first.key, second.key);
});

test('서버가 거절한 만들기는 남기지 않고, 로그인이 바뀌면 남긴 것도 비운다', async () => {
  for (const [error, isKept] of [
    [fail(400, 'INVALID_REQUEST'), false], [fail(409, 'ACTIVE_CALL_EXISTS'), false], [fail(401, 'UNAUTHORIZED'), true], [fail(503, 'X'), true], [network(), true],
  ] as const) {
    const memory = newMemory();
    await routed({ 'POST /customer/groups': [error], [`GET ${CURRENT}`]: [null], [`GET ${CURRENT_CALL}`]: [null] }, memory).session.create(TIMED);
    assert.equal(memory.creating !== null, isKept, error.code);
  }
  const memories = createMemories();
  const before = memories(1);
  before.creating = TIMED;
  memories(2);
  assert.equal(before.creating, null);
});

test('번호로 초대하면 만든 초대를 보여 주고, 답을 잃으면 같은 번호만 같은 키로 다시 보낸다', async () => {
  const { sent, session, state } = routed(reads(3, {
    [`GET ${CURRENT}`]: Array(10).fill(FOUND), [`POST ${INVITE}`]: [network(), fail(503, 'X'), phoneInvitation(2), phoneInvitation(3)],
    [`GET ${ROSTER}`]: [rawRoster(rawMember(1)), pendingRoster(2), pendingRoster(3)],
  }));
  await session.load();
  await session.invite(PHONE);
  assert.deepEqual([state().error, state().invitation, state().canEdit], ['안내 NETWORK', null, true]);
  await session.invite('01099998888');
  await session.invite(PHONE);
  assert.deepEqual(state().invitation, { invitationId: 'inv_p2', expiresAt: '2026-12-28T03:10:00Z', phone: PHONE });
  assert.equal(state().notice, '초대를 만들었어요.');
  await session.invite(PHONE); // 결과를 받은 뒤 같은 번호는 새 초대다
  assert.equal(state().invitation!.invitationId, 'inv_p3');
  const posts = sent.filter((one) => one.method === 'POST');
  assert.deepEqual(posts.map((one) => [one.key, one.body]), [
    ['k1', { channel: 'PHONE', phone: PHONE }], ['k2', { channel: 'PHONE', phone: '01099998888' }],
    ['k1', { channel: 'PHONE', phone: PHONE }], ['k3', { channel: 'PHONE', phone: PHONE }]]);
});

test('답을 잃은 초대를 취소한 뒤 같은 번호를 초대하면 취소된 옛 결과를 다시 받지 않는다', async () => {
  const { sent, session, state } = routed(reads(3, {
    [`GET ${CURRENT}`]: Array(9).fill(FOUND), [`POST ${INVITE}`]: [network(), phoneInvitation(3)], 'DELETE /customer/groups/g1/members/p2': [rawRemoved(2)],
    [`GET ${ROSTER}`]: [pendingRoster(2), rawRoster(rawMember(1)), pendingRoster(3)],
  }));
  await session.load();
  await session.invite(PHONE);
  await session.remove('p2');
  await session.invite(PHONE);
  const [first, second] = sent.filter((one) => one.method === 'POST');
  assert.notEqual(first.key, second.key);
  assert.equal(state().invitation!.invitationId, 'inv_p3');
});

test('다른 화면에서 초대를 바꾼 뒤 옛 201을 받아도 새 목록의 대기 초대만 소개한다', async () => {
  const { sent, seen, session, state } = routed(reads(3, {
    [`GET ${CURRENT}`]: Array(9).fill(FOUND),
    [`POST ${INVITE}`]: [network(), phoneInvitation(2), phoneInvitation(4)],
    [`GET ${ROSTER}`]: [pendingRoster(2), pendingRoster(3), pendingRoster(4)],
  }));
  await session.load();
  await session.invite(PHONE);
  await session.invite(PHONE);
  assert.equal(state().invitation, null);
  assert.equal(state().notice, '지금 전할 수 없는 초대예요.');
  assert.ok(seen.every((entry) => !entry.invitation));
  await session.invite(PHONE);
  assert.equal(state().invitation?.invitationId, 'inv_p4');
  assert.deepEqual(sent.filter(({ method }) => method === 'POST').map(({ key }) => key), ['k1', 'k1', 'k2']);
});

test('초대 거절 이유를 남기고, 빠르게 두 번 눌러도 한 번만 보낸다', async () => {
  for (const code of ['GROUP_FULL', 'ALREADY_GROUP_MEMBER', 'GROUP_READY_AT_REQUIRED']) {
    const { sent, session, state } = routed(reads(2, { [`GET ${CURRENT}`]: Array(5).fill(FOUND), [`POST ${INVITE}`]: [fail(409, code)] }));
    await session.load();
    await Promise.all([session.invite(PHONE), session.invite(PHONE)]);
    assert.equal(sent.filter((one) => one.method === 'POST').length, 1);
    assert.deepEqual([state().error, state().invitation, state().canEdit], [`안내 ${code}`, null, true]);
  }
});

test('한국 날짜와 시각을 휴대폰의 시간대와 상관없이 UTC로 바꾼다', () => {
  const before = process.env.TZ;
  process.env.TZ = 'America/New_York';
  try {
    for (const [day, time, readyAt] of [
      ['2026. 12. 31', '18:30', '2026-12-31T09:30:00Z'], ['20270101', '0830', '2026-12-31T23:30:00Z'], ['2028. 02. 29', '00:00', '2028-02-28T15:00:00Z'],
      ['2027. 02. 29', '10:00', null], ['2026. 13. 01', '10:00', null], ['2026. 12. 31', '24:00', null], ['2026. 12. 31', '10:60', null],
      ['2026. 12', '10:00', null], ['2026. 12. 31', '9:3', null], ['', '', null],
    ] as const) assert.equal(toReadyAt(day, time), readyAt, `${day} ${time}`);
  } finally {
    if (before === undefined) delete process.env.TZ;
    else process.env.TZ = before;
  }
});

test('출발 시각을 쓸 수 있는지 입력하는 동안 알려 준다', () => {
  const at = Date.parse('2026-12-31T09:30:00Z');
  assert.deepEqual(checkReady('', '', at), { readyAt: null, hint: '' });
  assert.match(checkReady('2026. 12. 31', '', at).hint, /모두 입력/);
  assert.match(checkReady('2026. 02. 30', '10:00', at).hint, /없는 날짜/);
  assert.deepEqual(checkReady('2026. 12. 31', '18:30', at), { readyAt: null, hint: '이미 지난 시각이에요.' });
  const ready = checkReady('2026. 12. 31', '18:30', at - 1);
  assert.equal(ready.readyAt, '2026-12-31T09:30:00Z');
  assert.match(ready.hint, /2026\. 12\. 31\..*출발/);
  assert.deepEqual(['1', '183', '18:30', '18:305'].map(timeInput), ['1', '18:3', '18:30', '18:30']);
  assert.deepEqual(['010 1234 5678', '01012345678', '010 1234 567', '011 1234 5678', ''].map(isMobile), [true, true, false, false, false]);
});

test('시각은 휴대폰의 시간대와 상관없이 한국 시각으로 보여 준다', () => {
  const before = process.env.TZ;
  process.env.TZ = 'America/New_York';
  try {
    assert.match(timeText('2026-12-28T15:00:30Z'), /2026\. 12\. 29\..*:00:30/);
    assert.equal(timeText(null), '제공되지 않음');
  } finally {
    if (before === undefined) delete process.env.TZ;
    else process.env.TZ = before;
  }
});

test('오류를 다음에 할 일로 나눈다', () => {
  assert.deepEqual(
    [network(), fail(503, 'X'), fail(429, 'X'), fail(401, 'X'), fail(403, 'X'), fail(404, 'X'), fail(410, 'X'), fail(409, 'X'), fail(400, 'X'), new Error('버그')].map(failureKind),
    ['retry', 'retry', 'retry', 'forbidden', 'forbidden', 'gone', 'gone', 'conflict', 'invalid', 'retry']);
});
