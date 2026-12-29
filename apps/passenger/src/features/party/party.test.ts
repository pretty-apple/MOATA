import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  NOT_READY, acceptBlockers, acceptBody, createGroupSession, createPartyApi, createResponseSession, failureKind,
  readinessFor, type GroupState, type Readiness, type Request, type ResponseState,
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

function server(...answers: (unknown | Promise<unknown>)[]) {
  const sent: Sent[] = [];
  const request = (async (method: string, path: string, options: { body?: unknown; idempotencyKey?: string } = {}) => {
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
    [fail(409, 'INVITATION_EXPIRED'), true], [fail(409, 'INVITATION_ALREADY_RESPONDED'), true], [fail(404, 'INVITATION_NOT_FOUND'), true],
    [fail(410, 'EXPIRED'), true], [fail(403, 'PHONE_NOT_VERIFIED'), false], [network(), false],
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
      assert.deepEqual(state(), { result, isClosed: false, isSending: false, error: '' }, String(moment));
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
    { invite_status: 'DECLINED' }, {}, { status: 'ACCEPTED' }, { invite_status: 'PENDING' }, { invite_status: 'ACCEPTED' });
  const body = acceptBody(READY, { pool: true, mixed: false });
  for (let i = 0; i < 4; i++) {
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

test('오류를 다음에 할 일로 나눈다', () => {
  assert.deepEqual(
    [network(), fail(503, 'X'), fail(429, 'X'), fail(401, 'X'), fail(403, 'X'), fail(404, 'X'), fail(410, 'X'), fail(409, 'X'), fail(400, 'X'), new Error('버그')].map(failureKind),
    ['retry', 'retry', 'retry', 'forbidden', 'forbidden', 'gone', 'gone', 'conflict', 'invalid', 'retry']);
});
