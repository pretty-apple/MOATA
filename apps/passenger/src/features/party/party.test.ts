import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createApi } from '../../../../packages/shared/src/api.ts';
import {
  NOT_READY, acceptBlockers, acceptBody, canChangePlan, createGroupSession, createPartyApi, createPlanSession, createResponseSession, failureKind,
  moveStop, readinessFor, type GroupState, type PartyApi, type Plan, type PlanState, type Readiness, type Request, type ResponseState, type Viewer,
} from './api.ts';
import { canReview, nextConditions, readyConditions, parseReadyMinutes, type NextConditions } from './readiness.ts';

type Sent = { method: string; path: string; body: any; key?: string };

const fail = (status: number, code: string) => Object.assign(new Error(`안내 ${code}`), { status, code });
const network = () => fail(0, 'NETWORK');

// 12/28 명세 초안의 응답. 'p2+p3'은 같은 곳에서 내리는 두 사람이다
const rawPlan = (version: number, order = ['p1', 'p2'], changes = {}) => ({
  route_plan_id: 'r1', route_version: version, is_recommended: order[0] === 'p1', duration_seconds: 390,
  stops: order.map((ids, i) => ({
    sequence: i + 1, participant_ids: ids.split('+'), name: ids === 'p1' ? '가역' : '남의 집', arrive_at: `2026-12-28T03:0${i}:00Z`, detour_seconds: i * 90,
  })),
  ...changes,
});
const rawGroup = (count = 1, changes = {}) => ({
  group_id: 'g1', confirmed_count: count,
  members: Array.from({ length: count }, (_, i) => ({
    participant_id: `p${i + 1}`, role: '확인 전', invite_status: 'ACCEPTED', display_name: `회원${i + 1}`,
    dropoff: { name: '남의 집', address: '서울 비밀로 3' }, is_phone_verified: true,
  })),
  ...changes,
});
const rawInvitation = { invitation_id: 'i1', invite_status: 'PENDING', expires_at: '2026-12-28T03:10:00Z' };

const EDITOR: Viewer = { isRepresentative: true, isGroupOnly: true, isBeforeRequest: true };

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

// 순서 변경 허용은 일행의 최신 조회에만 있다. 저장과 조회가 겹치는 시험은 ID 조회로 시작하므로, 그 답도 허용된 것으로 두고 겹침만 본다
function allowing(api: PartyApi): PartyApi {
  const allow = <A extends unknown[]>(call: (...args: A) => Promise<Plan>) =>
    async (...args: A): Promise<Plan> => ({ ...(await call(...args)), canEditStops: true });
  return { ...api, createPlan: allow(api.createPlan), readPlan: allow(api.readPlan), editStops: allow(api.editStops), resetStops: allow(api.resetStops) };
}

function planScreen(...answers: unknown[]) {
  const { api, sent } = server(...answers);
  return openPlan(allowing(api), sent);
}

// 실제 화면처럼 서버가 준 허용만 쓴다
function routeScreen(...answers: unknown[]) {
  const { api, sent } = server(...answers);
  return openPlan(api, sent);
}

function openPlan(api: PartyApi, sent: Sent[], groupId = 'g1') {
  const seen: PlanState[] = [];
  const session = createPlanSession(api, groupId, newKeys(), (state) => seen.push(state), 'p1');
  const leave = session.enter();
  const state = () => seen.at(-1)!;
  return {
    api, sent, leave, state,
    session: {
      ...session,
      edit: (order: string[], viewer: Viewer) => session.stopEditor(state(), viewer)?.edit(order) ?? Promise.resolve(),
      restore: (viewer: Viewer) => session.stopEditor(state(), viewer)?.restore() ?? Promise.resolve(),
    },
  };
}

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
  const { api, sent } = server(rawInvitation, rawGroup(1), { invite_status: 'DECLINED' }, rawPlan(1), rawPlan(1), rawPlan(2), rawPlan(3));
  assert.deepEqual(await api.invite('g/1', 'a'), { invitationId: 'i1', expiresAt: '2026-12-28T03:10:00Z' });
  assert.deepEqual(await api.members('g1'), {
    groupId: 'g1', confirmedCount: 1, members: [{ participantId: 'p1', name: '회원1', status: 'ACCEPTED' }],
  });
  assert.equal(await api.respond('i1', { decision: 'DECLINED' }, 'b'), 'DECLINED');
  await api.createPlan('g1', 5, 'c');
  assert.deepEqual(await api.readPlan('r1', 'p1'), {
    routePlanId: 'r1', version: 1, groupId: null, durationSeconds: 390, myFareEstimateKrw: null, isRecommended: true, hasAllParticipants: true,
    stops: [
      { ref: 'p1', sequence: 1, participantIds: ['p1'], isMine: true, name: '가역', arriveAt: '2026-12-28T03:00:00Z', detourSeconds: 0 },
      { ref: 'p2', sequence: 2, participantIds: ['p2'], isMine: false, name: null, arriveAt: '2026-12-28T03:01:00Z', detourSeconds: 90 },
    ],
  });
  await api.editStops('r1', 1, ['p2', 'p1'], 'd');
  await api.resetStops('r1', 2, 'e');
  assert.deepEqual(sent, [
    { method: 'POST', path: '/customer/groups/g%2F1/invitations', body: { channel: 'LINK', phone: null }, key: 'a' },
    { method: 'GET', path: '/customer/groups/g1/members', body: undefined, key: undefined },
    { method: 'POST', path: '/customer/invitations/i1/responses', body: { decision: 'DECLINED' }, key: 'b' },
    { method: 'POST', path: '/customer/route-plans', body: { group_id: 'g1', taxi_type: 'MEDIUM', detour_limit_minutes: 5 }, key: 'c' },
    { method: 'GET', path: '/customer/route-plans/r1', body: undefined, key: undefined },
    { method: 'PATCH', path: '/customer/route-plans/r1/stops', body: { route_version: 1, participant_ids: ['p2', 'p1'], is_reset: false }, key: 'd' },
    { method: 'PATCH', path: '/customer/route-plans/r1/stops', body: { route_version: 2, is_reset: true }, key: 'e' },
  ]);
});

test('서버가 잘못 보내도 다른 사람의 장소는 화면에 넘기지 않는다', async () => {
  const leaked = rawPlan(1);
  Object.assign(leaked.stops[1], { address: '서울 비밀로 3' });
  const group = rawGroup(2);
  Object.assign(group.members[1], { address: '서울 비밀로 3', phone: '01000000000' });
  const { api } = server(leaked, group, rawPlan(1));
  const plan = await api.readPlan('r1', 'p1');
  assert.deepEqual(plan.stops.map((stop) => stop.name), ['가역', null]);
  assert.doesNotMatch(JSON.stringify([plan, await api.members('g1')]), /비밀로|남의 집|0100/);
  const unknownMe = await api.readPlan('r1'); // 내가 누구인지 모르면 어느 곳도 내 하차지로 보지 않는다
  assert.deepEqual(unknownMe.stops.map((stop) => [stop.isMine, stop.name]), [[false, null], [false, null]]);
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

test('화면을 떠난 뒤의 오류는 보여 주지 않는다', async () => {
  const { answer, release } = held<unknown>();
  const { api } = server(answer);
  let state: PlanState | undefined;
  const session = createPlanSession(api, 'g1', newKeys(), (next) => (state = next));
  const leave = session.enter();
  const late = session.load('r1');
  leave();
  release(fail(500, 'UNKNOWN'));
  await late;
  assert.equal(state!.error, '');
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

test('409면 최신 경로를 다시 읽고 이유를 보여 준다', async () => {
  const { sent, session, state } = planScreen(rawPlan(1), fail(409, 'VERSION_CONFLICT'), rawPlan(4, ['p2', 'p1']), rawPlan(5));
  await session.load('r1');
  await session.edit(['p2', 'p1'], EDITOR);
  assert.deepEqual([state().plan!.version, state().error, state().isSending], [4, '안내 VERSION_CONFLICT', false]);
  await session.restore(EDITOR);
  assert.deepEqual(sent.at(-1)!.body, { route_version: 4, is_reset: true });
  assert.deepEqual(sent.filter((one) => one.method === 'PATCH').map((one) => one.key), ['k1', 'k2']);
  assert.equal(state().error, '');
});

test('순서 바꾸기가 끊기면 같은 버전과 같은 키로 다시 보낸다', async () => {
  const { sent, session, state } = planScreen(rawPlan(1), network(), rawPlan(2, ['p2', 'p1']));
  await session.load('r1');
  await session.edit(['p2', 'p1'], EDITOR);
  assert.equal(state().plan!.version, 1);
  await session.edit(['p2', 'p1'], EDITOR);
  assert.deepEqual(sent[1], sent[2]);
  assert.equal(state().plan!.version, 2);
});

test('복원해서 v3이 된 뒤에는 이전 키의 v2 영수증도, 늦은 v2 조회도 v3을 덮지 않는다', async () => {
  const slow = held<unknown>();
  const { api, sent, session, state } = planScreen(
    rawPlan(1), network(), rawPlan(2, ['p2', 'p1']), rawPlan(3), slow.answer, rawPlan(2, ['p2', 'p1']), rawPlan(3));
  await session.load('r1');
  await session.edit(['p2', 'p1'], EDITOR); // 서버에는 v2로 저장됐지만 답을 받지 못했다
  await session.load();
  assert.equal(state().plan!.version, 2);
  const restoring = session.restore(EDITOR);
  const late = session.load();
  await restoring;
  assert.equal(state().plan!.version, 3);
  slow.release(rawPlan(2, ['p2', 'p1']));
  await late;
  assert.equal(state().plan!.version, 3);

  const first = sent.find((one) => one.method === 'PATCH')!;
  const receipt = await api.editStops('r1', first.body.route_version, first.body.participant_ids, first.key!);
  assert.equal(receipt.version, 2);
  const before = sent.length;
  const received = session.receive(receipt);
  assert.deepEqual([state().plan!.version, state().plan!.isRecommended], [3, true]);
  await received;
  assert.deepEqual([state().plan!.version, state().error, state().isLoading], [3, '', false]);
  assert.deepEqual(sent.slice(before).map((one) => [one.method, one.path]), [['GET', '/customer/route-plans/r1']]);
});

test('옛 영수증을 받으면 최신 경로를 한 번만 다시 읽고, 그 답이 더 낮아도 또 읽지 않는다', async () => {
  for (const [latest, version] of [[rawPlan(5), 5], [rawPlan(2), 3], [network(), 3]] as const) {
    const { sent, session, state } = planScreen(rawPlan(3), latest);
    await session.load('r1');
    await session.receive({ ...state().plan!, version: 2 });
    assert.equal(state().plan!.version, version);
    assert.equal(state().isLoading, false);
    assert.equal(sent.length, 2);
  }
});

test('끊긴 만들기를 같은 키로 다시 보내 옛 영수증이 오면 보던 경로를 두고 최신 경로를 다시 읽는다', async () => {
  const { sent, session, state } = planScreen(network(), rawPlan(3), rawPlan(1), rawPlan(4));
  await session.create(5);
  await session.load('r1');
  await session.create(5);
  assert.deepEqual(sent.map((one) => [one.method, one.key]), [['POST', 'k1'], ['GET', undefined], ['POST', 'k1'], ['GET', undefined]]);
  assert.deepEqual([state().plan!.version, state().error, state().isSending], [4, '', false]);
});

const secondPlan = (version: number) => rawPlan(version, undefined, { route_plan_id: 'r2' });

test('새 경로를 만들기 전에 시작한 조회는 어떤 답이 와도 새 경로를 바꾸지 않는다', async () => {
  for (const answer of [fail(404, 'ROUTE_PLAN_NOT_FOUND'), fail(403, 'X'), fail(401, 'X'), fail(500, 'X'), rawPlan(1), rawPlan(9)]) {
    const slow = held<unknown>();
    const { sent, session, state } = planScreen(rawPlan(1), slow.answer, secondPlan(2), secondPlan(2));
    await session.load('r1');
    const late = session.load();
    await session.create(5);
    assert.equal(state().isLoading, false);
    slow.release(answer);
    await late;
    assert.deepEqual([state().plan!.routePlanId, state().plan!.version, state().error, state().isLoading], ['r2', 2, '', false]);
    await session.load('r1');
    assert.equal(sent.at(-1)!.path, '/customer/route-plans/r2');
    assert.deepEqual([state().plan!.version, state().error], [2, '']);
  }
});

test('첫 조회가 끝나기 전에 만든 경로도 옛 ID의 오류로 사라지지 않는다', async () => {
  const slow = held<unknown>();
  const { session, state } = planScreen(slow.answer, secondPlan(2));
  const late = session.load('r1');
  await session.create(5);
  slow.release(fail(404, 'ROUTE_PLAN_NOT_FOUND'));
  await late;
  assert.deepEqual([state().plan!.routePlanId, state().error, state().isLoading], ['r2', '', false]);
});

test('저장하는 동안 시작한 조회도 저장이 끝나면 버린다', async () => {
  for (const answer of [fail(404, 'ROUTE_PLAN_NOT_FOUND'), fail(500, 'X'), rawPlan(1)]) {
    const saving = held<unknown>();
    const slow = held<unknown>();
    const { session, state } = planScreen(rawPlan(1), saving.answer, slow.answer);
    await session.load('r1');
    const created = session.create(5);
    const late = session.load();
    assert.equal(state().isLoading, true);
    saving.release(secondPlan(2));
    await created;
    assert.equal(state().isLoading, false);
    slow.release(answer);
    await late;
    assert.deepEqual([state().plan!.routePlanId, state().plan!.version, state().error, state().isLoading], ['r2', 2, '', false]);
  }
});

test('조회하는 동안 다른 경로를 받았으면 옛 ID의 오류로 지우지 않는다', async () => {
  for (const status of [401, 403, 404, 500]) {
    const slow = held<unknown>();
    const { session, state } = planScreen(rawPlan(1), slow.answer);
    await session.load('r1');
    const late = session.load();
    await session.receive({ ...state().plan!, routePlanId: 'r2', version: 2 });
    slow.release(fail(status, 'X'));
    await late;
    assert.deepEqual([state().plan!.routePlanId, state().error, state().isLoading], ['r2', '', false], String(status));
  }
});

test('볼 수 없게 된 경로는 과거 답으로 되살리지 않고, 새로 읽어 성공하면 같은 버전도 보여 준다', async () => {
  for (const status of [401, 403]) {
    const slow = held<unknown>();
    const { sent, session, state } = planScreen(rawPlan(3), fail(status, 'X'), slow.answer, rawPlan(3), fail(status, 'X'), rawPlan(3));
    await session.load('r1');
    const past = state().plan!;
    const writing = session.edit(['p2', 'p1'], EDITOR);
    const late = session.load();
    await writing;
    slow.release(rawPlan(3));
    await late;
    await session.receive(past);
    assert.deepEqual([state().plan, state().error, state().isLoading, sent.length], [null, '안내 X', false, 3]);
    await session.load();
    assert.deepEqual([state().plan!.version, state().error], [3, '']);

    await session.load(); // 조회에서 볼 수 없다고 해도 같다
    await session.receive(past);
    assert.equal(state().plan, null);
    await session.load('r1');
    assert.equal(state().plan!.version, 3);
  }
});

type PlanSession = ReturnType<typeof planScreen>['session'];
const createRoute = (session: PlanSession) => session.create(5);
const writes: ((session: PlanSession) => Promise<void>)[] = [
  createRoute, (session) => session.edit(['p1', 'p2'], EDITOR), (session) => session.restore(EDITOR),
];

test('저장 중인 경로를 조회하다 권한을 잃으면 바로 숨기고 늦은 저장 답은 버린다', async () => {
  for (const status of [401, 403]) {
    for (const write of writes) {
      for (const answer of [rawPlan(4), fail(503, 'LATE'), fail(409, 'VERSION_CONFLICT')]) {
        const slow = held<unknown>();
        const saving = held<unknown>();
        const before = rawPlan(3, ['p2', 'p1']);
        const { sent, session, state } = planScreen(before, saving.answer, slow.answer, before, rawPlan(4));
        await session.load('r1');
        const late = write(session);
        const reading = session.load();
        slow.release(fail(status, 'X'));
        await reading;
        assert.deepEqual([state().plan, state().error, state().isLoading, state().isSending], [null, '안내 X', false, true]);
        saving.release(answer);
        await late;
        assert.deepEqual([state().plan, state().error, state().isLoading, state().isSending], [null, '안내 X', false, false]);
        assert.deepEqual([sent.length, state().canReload], [3, true]);

        await session.load(); // 새 조회가 성공해야 다시 보이고, 같은 저장은 같은 키로 보낸다
        assert.deepEqual([state().plan!.version, state().error], [3, '']);
        await write(session);
        assert.equal(state().plan!.version, 4);
        assert.equal(sent[4].key, sent[1].key);
      }
    }
  }
});

test('저장한 경로를 받지 못했으면 진행 중이던 조회가 나중에 권한을 잃었다고 해도 숨긴다', async () => {
  const unsaved = [[fail(503, 'Y'), /안내 Y/], [rawPlan(4, undefined, { group_id: 'g2' }), /다른 일행/]] as const;
  for (const status of [401, 403]) {
    for (const write of writes) {
      for (const isReadFirst of write === createRoute ? [true, false] : [false]) {
        for (const [answer, message] of unsaved) {
          const slow = held<unknown>();
          const saving = held<unknown>();
          const before = rawPlan(3, ['p2', 'p1']);
          const { session, state } = planScreen(before, ...(isReadFirst ? [slow.answer, saving.answer] : [saving.answer, slow.answer]), before);
          await session.load('r1');
          const first = isReadFirst ? session.load() : null;
          const writing = write(session);
          const reading = first ?? session.load();
          saving.release(answer);
          await writing;
          assert.deepEqual([state().plan!.version, state().isLoading, state().isSending], [3, true, false]);
          assert.match(state().error, message);
          slow.release(fail(status, 'X'));
          await reading;
          assert.deepEqual([state().plan, state().error, state().canReload, state().isLoading], [null, '안내 X', true, false]);
          await session.load();
          assert.deepEqual([state().plan!.version, state().error], [3, '']);
        }
      }
    }
  }
});

test('저장한 경로를 받은 뒤에는 저장 중에 시작한 조회의 권한 오류도 무시한다', async () => {
  for (const status of [401, 403]) {
    for (const write of writes) {
      const slow = held<unknown>();
      const { session, state } = planScreen(rawPlan(3, ['p2', 'p1']), rawPlan(4), slow.answer);
      await session.load('r1');
      const writing = write(session);
      const late = session.load();
      await writing;
      assert.deepEqual([state().plan!.version, state().isLoading], [4, false]);
      slow.release(fail(status, 'X'));
      await late;
      assert.deepEqual([state().plan!.version, state().error, state().isLoading, state().isSending], [4, '', false, false]);
    }
  }
});

test('409 뒤에는 새로 시작한 조회의 답만 따른다', async () => {
  for (const status of [401, 403]) {
    for (const write of writes) {
      for (const [answer, version] of [[rawPlan(4), 4], [fail(status, 'X'), undefined]] as const) {
        const slow = held<unknown>();
        const latest = held<unknown>();
        const { sent, session, state } = planScreen(rawPlan(3, ['p2', 'p1']), fail(409, 'VERSION_CONFLICT'), slow.answer, latest.answer);
        await session.load('r1');
        const writing = write(session);
        const late = session.load();
        await tick();
        assert.equal(sent.length, 4);
        slow.release(fail(status, 'OLD'));
        await late;
        assert.deepEqual([state().plan!.version, state().isLoading, state().isSending], [3, true, true]);
        latest.release(answer);
        await writing;
        assert.deepEqual([state().plan?.version, state().error], [version, '안내 VERSION_CONFLICT']);
        assert.deepEqual([state().isLoading, state().isSending], [false, false]);
      }
    }
  }
});

test('저장이 끊긴 뒤 먼저 시작한 조회가 끝나도 저장 오류를 남긴다', async () => {
  for (const answer of [rawPlan(1), fail(500, 'OLD')]) {
    const slow = held<unknown>();
    const { session, state } = planScreen(rawPlan(1), network(), slow.answer);
    await session.load('r1');
    const writing = session.edit(['p2', 'p1'], EDITOR);
    const late = session.load();
    await writing;
    slow.release(answer);
    await late;
    assert.deepEqual([state().plan!.version, state().error, state().isLoading], [1, '안내 NETWORK', false]);
  }
});

test('저장하다 경로가 사라졌으면 그 경로의 늦은 권한 오류로 새 경로를 버리지 않는다', async () => {
  for (const status of [401, 403]) {
    const slow = held<unknown>();
    const saving = held<unknown>();
    const { session, state } = planScreen(rawPlan(1), fail(404, 'ROUTE_PLAN_NOT_FOUND'), slow.answer, saving.answer);
    await session.load('r1');
    const writing = session.edit(['p2', 'p1'], EDITOR);
    const late = session.load();
    await writing;
    assert.deepEqual([state().plan, state().error, state().isLoading], [null, '안내 ROUTE_PLAN_NOT_FOUND', false]);
    const creating = session.create(5);
    slow.release(fail(status, 'X'));
    await late;
    saving.release(secondPlan(2));
    await creating;
    assert.deepEqual([state().plan!.routePlanId, state().error, state().isSending], ['r2', '', false]);
  }
});

test('경로를 저장하는 동안 권한을 잃으면 늦은 답은 버리고 다시 읽지도 않는다', async () => {
  for (const status of [401, 403]) {
    for (const write of writes) {
      for (const answer of [rawPlan(4), fail(409, 'VERSION_CONFLICT'), fail(403, 'LATE'), fail(404, 'LATE'), network()]) {
        const saving = held<unknown>();
        const before = rawPlan(3, ['p2', 'p1']);
        const { sent, session, state } = planScreen(before, saving.answer, fail(status, 'X'), before, rawPlan(4));
        await session.load('r1');
        const late = write(session);
        await session.load();
        assert.deepEqual([state().plan, state().error, state().isSending], [null, '안내 X', true]);
        saving.release(answer);
        await late;
        assert.deepEqual([state().plan, state().error, state().isLoading, state().isSending], [null, '안내 X', false, false]);
        assert.deepEqual([sent.length, state().canReload], [3, true]);

        await session.load(); // 새 조회가 성공하면 같은 버전도 보이고, 같은 저장은 같은 키로 보낸다
        assert.deepEqual([state().plan!.version, state().error], [3, '']);
        await write(session);
        assert.equal(state().plan!.version, 4);
        assert.equal(sent[4].key, sent[1].key);
      }
    }
  }
});

test('경로 저장 답과 권한을 잃었다는 조회 답이 연달아 와도 저장 답을 버리고 다시 읽지 않는다', async () => {
  for (const status of [401, 403]) {
    for (const write of writes) {
      for (const answer of [rawPlan(4), fail(409, 'VERSION_CONFLICT'), fail(403, 'LATE'), fail(404, 'LATE'), network()]) {
        for (const isSavedFirst of [true, false]) {
          const saving = held<unknown>();
          const reading = held<unknown>();
          const before = rawPlan(3, ['p2', 'p1']);
          const { sent, session, state } = planScreen(before, saving.answer, reading.answer, before, rawPlan(4));
          await session.load('r1');
          const both = [write(session), session.load()];
          if (isSavedFirst) saving.release(answer);
          reading.release(fail(status, 'X')); // 두 답 사이에 await가 없다
          if (!isSavedFirst) saving.release(answer);
          await Promise.all(both);
          assert.deepEqual([state().plan, state().error, state().isLoading, state().isSending], [null, '안내 X', false, false]);
          assert.deepEqual([sent.length, state().canReload], [3, true]);

          await session.load();
          await write(session);
          assert.equal(state().plan!.version, 4);
          assert.equal(sent[4].key, sent[1].key);
        }
      }
    }
  }
});

test('경로 저장 답이 온 직후 어느 순간에 화면을 바꿔도 이미 쓴 경로만 남고, 버린 저장은 같은 키로 다시 보낸다', async () => {
  for (const answer of [rawPlan(4), fail(409, 'VERSION_CONFLICT')]) {
    const used = new Set<boolean>();
    for (const moment of MOMENTS) {
      const saving = held<unknown>();
      const { sent, session, state } = planScreen(rawPlan(3), saving.answer, rawPlan(4), rawPlan(4));
      await session.load('r1');
      const late = session.create(5);
      saving.release(answer);
      await passMoments(moment);
      const version = state().plan!.version;
      const count = sent.length;
      const isUsed = version === 4 || count === 3; // 409를 썼으면 최신 경로를 다시 읽기 시작했다
      session.enter();
      await late;
      assert.deepEqual([state().plan!.version, sent.length, state().error], [version, count, ''], String(moment));
      assert.deepEqual([state().isLoading, state().isSending], [false, false]);
      await session.create(5);
      const keys = sent.filter((one) => one.method === 'POST').map((one) => one.key);
      assert.deepEqual(keys, ['k1', isUsed && !(answer instanceof Error) ? 'k2' : 'k1'], String(moment));
      used.add(isUsed);
    }
    assert.equal(used.size, 2);
  }
});

test('볼 수 없는 동안 만든 경로는 새 조회가 성공한 뒤에 보여 준다', async () => {
  const { sent, session, state } = planScreen(rawPlan(1), fail(403, 'X'), secondPlan(2), network(), secondPlan(2));
  await session.load('r1');
  await session.load();
  await session.create(5);
  assert.deepEqual([state().plan, state().error, state().canReload, state().isSending], [null, '안내 NETWORK', true, false]);
  await session.load();
  assert.deepEqual([state().plan!.routePlanId, state().error], ['r2', '']);
  assert.equal(sent.at(-1)!.path, '/customer/route-plans/r2');
});

test('만들 권한이 없다는 답이면 그사이 읽은 경로도 숨기고 다시 확인하게 한다', async () => {
  for (const status of [401, 403]) {
    const saving = held<unknown>();
    const { session, state } = planScreen(saving.answer, rawPlan(1), rawPlan(1));
    const creating = session.create(5);
    await session.load('r1');
    assert.equal(state().plan!.version, 1);
    saving.release(fail(status, 'X'));
    await creating;
    assert.deepEqual([state().plan, state().error, state().canReload, state().isSending], [null, '안내 X', true, false]);
    await session.load();
    assert.equal(state().plan!.version, 1);
  }
});

test('경로를 만드는 동안 앞의 경로가 사라진 것은 권한을 잃은 것이 아니므로 새 경로를 보여 준다', async () => {
  const saving = held<unknown>();
  const { session, state } = planScreen(rawPlan(1), saving.answer, fail(404, 'ROUTE_PLAN_NOT_FOUND'));
  await session.load('r1');
  const creating = session.create(5);
  await session.load();
  assert.deepEqual([state().plan, state().canReload], [null, false]);
  saving.release(secondPlan(2));
  await creating;
  assert.deepEqual([state().plan!.routePlanId, state().error, state().canReload, state().isSending], ['r2', '', true, false]);
});

test('처음에 경로 ID 없이 만들었어도 권한을 잃은 뒤 다시 읽을 수 있고, 사라졌으면 읽을 것이 없다', async () => {
  const { session, state } = planScreen(rawPlan(1), fail(403, 'X'), rawPlan(1), fail(404, 'ROUTE_PLAN_NOT_FOUND'));
  assert.equal(state().canReload, false);
  await session.create(5);
  await session.load();
  assert.deepEqual([state().plan, state().canReload], [null, true]);
  await session.load();
  assert.deepEqual([state().plan!.version, state().error], [1, '']);
  await session.load();
  assert.deepEqual([state().plan, state().canReload], [null, false]);
});

test('409 뒤 최신 경로를 읽는 동안에는 다시 보내지 않는다', async () => {
  const latest = held<unknown>();
  const { sent, session, state } = planScreen(rawPlan(1), fail(409, 'VERSION_CONFLICT'), latest.answer);
  await session.load('r1');
  const first = session.edit(['p2', 'p1'], EDITOR);
  await new Promise((done) => setTimeout(done, 0));
  assert.deepEqual([sent.length, state().isSending], [3, true]);
  await session.restore(EDITOR);
  assert.equal(sent.length, 3);
  latest.release(rawPlan(2));
  await first;
  assert.deepEqual([state().plan!.version, state().error, state().isSending], [2, '안내 VERSION_CONFLICT', false]);
});

test('사라진 경로는 지우고, 늦게 온 같은 경로로 되살리지 않는다', async () => {
  const { api, session, state } = planScreen(rawPlan(3), fail(404, 'ROUTE_PLAN_NOT_FOUND'), rawPlan(3), rawPlan(4, ['p1', 'p2'], { route_plan_id: 'r2' }));
  await session.load('r1');
  await session.edit(['p2', 'p1'], EDITOR);
  assert.equal(state().plan, null);
  session.receive(await api.readPlan('r1'));
  assert.equal(state().plan, null);
  await session.create(5);
  assert.deepEqual([state().plan!.routePlanId, state().plan!.version], ['r2', 4]);
});

test('다른 일행의 경로는 보여 주지 않는다', async () => {
  const { session, state } = planScreen(rawPlan(1, ['p1', 'p2'], { group_id: 'g2' }));
  await session.load('r1');
  assert.equal(state().plan, null);
  assert.notEqual(state().error, '');
});

test('저장한 답에 다른 일행이 적혀 있으면 보던 경로를 두고 같은 키로 다시 보낸다', async () => {
  for (const group_id of ['g2', '', null, 7]) {
    for (const write of writes) {
      const { sent, session, state } = planScreen(
        rawPlan(3, ['p2', 'p1']), rawPlan(4, undefined, { group_id }), rawPlan(4, undefined, { group_id: 'g1' }), rawPlan(5));
      await session.load('r1');
      await write(session);
      assert.deepEqual([state().plan!.version, state().seen, state().isSending, sent.length], [3, 3, false, 2], String(group_id));
      assert.match(state().error, /다른 일행/);
      await write(session);
      assert.deepEqual([state().plan!.version, state().error], [4, '']);
      assert.deepEqual(sent[1], sent[2]);
      await write(session); // 일행이 없는 답은 그대로 받는다
      assert.deepEqual([state().plan!.version, state().error], [5, '']);
      assert.deepEqual(sent.slice(1).map((one) => one.key), ['k1', 'k1', 'k2']);
    }
  }
});

test('조회한 답에 잘못된 일행이 적혀 있으면 어느 조회에서도 받지 않고, 뒤에 온 더 낮은 정상 버전을 받는다', async () => {
  for (const group_id of [null, '', ' ', 7, ' g1 ', 'g2']) {
    const wrong = rawPlan(8, undefined, { group_id });
    const right = rawPlan(6, undefined, { group_id: 'g1' });
    const name = JSON.stringify(group_id);

    const first = planScreen(wrong, right, rawPlan(7));
    await first.session.load('r1');
    assert.deepEqual([first.state().plan, first.state().seen, first.state().canReload, first.state().isLoading], [null, 0, false, false], name);
    assert.match(first.state().error, /다른 일행/);
    await first.session.load('r1');
    assert.deepEqual([first.state().plan!.version, first.state().error], [6, ''], name);
    await first.session.load(); // 일행이 없는 답은 그대로 받는다
    assert.deepEqual([first.state().plan!.version, first.state().error], [7, ''], name);

    const reads: ((session: PlanSession, past: NonNullable<PlanState['plan']>) => Promise<void>)[] = [
      (session) => session.load(), (session, past) => session.receive({ ...past, version: 4 }),
    ];
    for (const read of reads) {
      const { session, state } = planScreen(rawPlan(5), wrong, right);
      await session.load('r1');
      const past = state().plan!;
      await read(session, past);
      assert.deepEqual([state().plan!.version, state().seen, state().isLoading], [5, 5, false], name);
      assert.match(state().error, /다른 일행/);
      await read(session, past);
      assert.deepEqual([state().plan!.version, state().error], [6, ''], name);
    }

    for (const write of writes) {
      const { sent, session, state } = planScreen(rawPlan(5, ['p2', 'p1']), fail(409, 'VERSION_CONFLICT'), wrong, right);
      await session.load('r1');
      await write(session);
      assert.deepEqual([state().plan!.version, state().seen, state().error, state().isSending], [5, 5, '안내 VERSION_CONFLICT', false], name);
      await session.load();
      assert.deepEqual([state().plan!.version, state().error, sent.length], [6, '', 4], name);
    }
  }
});

test('일행을 모르고 조회해도 적힌 일행의 형식은 확인한다', async () => {
  for (const group_id of [null, '', ' ', 7]) {
    await assert.rejects(server(rawPlan(1, undefined, { group_id })).api.readPlan('r1'), /다른 일행/, JSON.stringify(group_id));
  }
  assert.equal((await server(rawPlan(1, undefined, { group_id: 'g2' })).api.readPlan('r1')).groupId, 'g2');
  assert.equal((await server(rawPlan(1)).api.readPlan('r1')).groupId, null);
});

test('옛 영수증을 받아 다시 읽는 데 성공하면 앞의 조회 오류만 지우고 저장 오류는 남긴다', async () => {
  const read = planScreen(rawPlan(3), fail(500, 'X'), rawPlan(4));
  await read.session.load('r1');
  const past = { ...read.state().plan!, version: 2 };
  await read.session.load();
  assert.equal(read.state().error, '안내 X');
  await read.session.receive(past);
  assert.deepEqual([read.state().plan!.version, read.state().error], [4, '']);

  for (const error of [network(), fail(500, 'X')]) { // 조회 오류와 문구가 같은 저장 오류도 남긴다
    const slow = held<unknown>();
    const { session, state } = planScreen(rawPlan(3), fail(500, 'X'), error, slow.answer);
    await session.load('r1');
    await session.load();
    const writing = session.edit(['p2', 'p1'], EDITOR);
    const reading = session.receive(past);
    await writing;
    slow.release(rawPlan(4));
    await reading;
    assert.deepEqual([state().plan!.version, state().error, state().isLoading], [4, error.message, false]);
  }

  const conflict = planScreen(rawPlan(3), fail(500, 'X'), fail(409, 'VERSION_CONFLICT'), rawPlan(4), rawPlan(5));
  await conflict.session.load('r1');
  await conflict.session.load();
  await conflict.session.edit(['p2', 'p1'], EDITOR);
  await conflict.session.receive(past);
  assert.deepEqual([conflict.state().plan!.version, conflict.state().error], [5, '안내 VERSION_CONFLICT']);
});

test('옛 영수증으로 시작한 조회가 늦게 실패해도 저장 오류를 조회 오류로 바꾸지 않아 다음 조회가 지우지 않는다', async () => {
  for (const late of [fail(503, 'SAVE'), fail(500, 'READ')]) { // 저장 오류와 문구가 같아도, 달라도 같다
    const slow = held<unknown>();
    const { sent, session, state } = planScreen(rawPlan(3), fail(503, 'SAVE'), slow.answer, rawPlan(3), rawPlan(4, ['p2', 'p1']));
    await session.load('r1');
    const past = { ...state().plan!, version: 2 };
    const writing = session.edit(['p2', 'p1'], EDITOR);
    const reading = session.receive(past);
    await writing;
    slow.release(late);
    await reading;
    assert.deepEqual([state().plan!.version, state().error, state().isLoading], [3, '안내 SAVE', false]);
    await session.receive(past);
    assert.deepEqual([state().plan!.version, state().error, state().isLoading], [3, '안내 SAVE', false]);
    await session.edit(['p2', 'p1'], EDITOR); // 다시 저장하면 같은 키로 보내고 오류를 지운다
    assert.deepEqual(sent[1], sent[4]);
    assert.deepEqual([state().plan!.version, state().error], [4, '']);
  }

  for (const status of [401, 403]) { // 권한을 잃었으면 경로를 숨기고 그 이유를 보여 준다
    const slow = held<unknown>();
    const { session, state } = planScreen(rawPlan(3), fail(503, 'SAVE'), slow.answer);
    await session.load('r1');
    const writing = session.edit(['p2', 'p1'], EDITOR);
    const reading = session.receive({ ...state().plan!, version: 2 });
    await writing;
    slow.release(fail(status, 'X'));
    await reading;
    assert.deepEqual([state().plan, state().error, state().canReload], [null, '안내 X', true]);
  }

  const read = planScreen(rawPlan(3), fail(500, 'A'), fail(500, 'B'), rawPlan(4)); // 조회 오류만 있으면 새 오류로 바꾸고 성공하면 지운다
  await read.session.load('r1');
  const past = { ...read.state().plan!, version: 2 };
  for (const error of ['안내 A', '안내 B', '']) {
    await read.session.receive(past);
    assert.equal(read.state().error, error);
  }
  assert.equal(read.state().plan!.version, 4);
});

test('경로 조회가 실패한 직후 어느 순간에 다시 읽어도 성공하면 옛 오류를 남기지 않는다', async () => {
  for (const status of [403, 500]) {
    for (const moment of MOMENTS) {
      const slow = held<unknown>();
      const { session, state } = planScreen(rawPlan(1), slow.answer, rawPlan(2));
      await session.load('r1');
      const late = session.load();
      slow.release(fail(status, 'OLD'));
      await passMoments(moment);
      await session.load();
      await late;
      assert.deepEqual([state().plan!.version, state().error, state().isLoading], [2, '', false], String(moment));
    }
  }
});

test('바꿀 수 없는 경로와 온전하지 않은 순서는 보내지 않는다', async () => {
  const one = planScreen(rawPlan(1, ['p1']));
  await one.session.load('r1');
  await one.session.edit(['p1'], EDITOR);
  await one.session.restore(EDITOR);
  assert.equal(one.sent.length, 1);

  const two = planScreen(rawPlan(1));
  await two.session.load('r1');
  for (const order of [['p1'], ['p1', 'p1'], ['p1', 'p3'], ['p1', 'p2', 'p2']]) await two.session.edit(order, EDITOR);
  assert.equal(two.sent.length, 1);
});

test('서버가 허용했어도 대표·일행 전용·신청 전이 아니라고 알려졌으면 순서를 바꾸지 않는다', async () => {
  const { sent, session, state } = planScreen(rawPlan(1));
  await session.load('r1');
  for (const viewer of [EDITOR, {}]) assert.equal(canChangePlan(state().plan!, viewer), true);
  for (const name of ['isRepresentative', 'isGroupOnly', 'isBeforeRequest']) {
    const viewer: Viewer = { ...EDITOR, [name]: false };
    assert.equal(canChangePlan(state().plan!, viewer), false, JSON.stringify(viewer));
    await session.edit(['p2', 'p1'], viewer);
    await session.restore(viewer);
  }
  assert.equal(sent.length, 1);
});

test('같은 곳에서 내리는 두 사람은 함께 옮기고 참여자 전체를 보낸다', async () => {
  const { sent, session, state } = planScreen(rawPlan(1, ['p1', 'p3+p2', 'p4']), rawPlan(2, ['p3+p2', 'p1', 'p4']));
  await session.load('r1');
  const order = moveStop(state().plan!.stops.map((stop) => stop.ref), 1, -1);
  await session.edit(order, EDITOR);
  assert.deepEqual(sent[1].body, { route_version: 1, participant_ids: ['p3', 'p2', 'p1', 'p4'], is_reset: false });
  assert.deepEqual(state().plan!.stops.map((stop) => stop.participantIds), [['p3', 'p2'], ['p1'], ['p4']]);
});

test('참여자 ID가 빠지거나 겹치면 순서는 못 바꾸고 추천 복원만 할 수 있다', async () => {
  for (const participant_ids of [undefined, [], [''], [7], ['p1']]) {
    const broken = rawPlan(1);
    Object.assign(broken.stops[1], { participant_ids });
    const { sent, session, state } = planScreen(broken, rawPlan(2));
    await session.load('r1');
    const refs = state().plan!.stops.map((stop) => stop.ref);
    assert.equal(state().plan!.hasAllParticipants, false);
    assert.equal(new Set(refs).size, 2);
    await session.edit([...refs].reverse(), EDITOR);
    assert.equal(sent.length, 1, JSON.stringify(participant_ids));
    await session.restore(EDITOR);
    assert.deepEqual(sent[1].body, { route_version: 1, is_reset: true });
  }
});

test('누구의 하차지인지 분명하지 않으면 어느 곳의 이름과 시간도 넘기지 않는다', async () => {
  const cases: [unknown, unknown][] = [[['p1'], ['p1']], [['p1', 'p1'], ['p2']], [['p1'], ['p2', 'p1']], [['p1'], undefined], [['p1'], ['']], [['p2'], ['p3']]];
  for (const ids of cases) {
    const raw = rawPlan(1, ['p1', 'p1']);
    raw.stops.forEach((stop, i) => Object.assign(stop, { participant_ids: ids[i] }));
    const plan = await server(raw).api.readPlan('r1', 'p1');
    for (const { isMine, name, arriveAt, detourSeconds } of plan.stops) {
      assert.deepEqual([isMine, name, arriveAt, detourSeconds], [false, null, null, null], JSON.stringify(ids));
    }
  }
});

test('참여자 ID에 구분 기호가 있어도 하차지의 이름이 겹치지 않는다', async () => {
  for (const [first, second] of [[['a+b'], ['a', 'b']], [['a+b'], ['a%2Bb']]]) {
    const raw = rawPlan(1);
    Object.assign(raw.stops[0], { participant_ids: first });
    Object.assign(raw.stops[1], { participant_ids: second });
    const { sent, session, state } = planScreen(raw, rawPlan(2));
    await session.load('r1');
    const refs = state().plan!.stops.map((stop) => stop.ref);
    assert.equal(new Set(refs).size, 2);
    await session.edit([...refs].reverse(), EDITOR);
    assert.deepEqual(sent[1].body.participant_ids, [...second, ...first]);
  }
});

test('음수이거나 정확히 담을 수 없는 버전은 거부한다', async () => {
  for (const route_version of [-1, 1.5, NaN, Infinity, 2 ** 53, '2', null]) {
    const { session, state } = planScreen(rawPlan(1), rawPlan(2, undefined, { route_version }));
    await session.load('r1');
    await session.load();
    assert.equal(state().plan!.version, 1, String(route_version));
    assert.match(state().error, /버전을 확인할 수 없어요/);
  }
});

test('경로 ID가 다르거나 버전·순서가 빠진 답은 거부하고 보던 경로를 남긴다', async () => {
  const wrong = [
    rawPlan(2, undefined, { route_plan_id: 'r2' }), rawPlan(2, undefined, { route_plan_id: undefined }),
    rawPlan(2, undefined, { route_version: undefined }), rawPlan(2, undefined, { route_version: undefined, version: 2 }), // 서비스 내부 이름
    rawPlan(2, undefined, { stops: undefined }), rawPlan(2, undefined, { stops: [{ participant_ids: ['p1'] }] }),
  ];
  const { session, state } = planScreen(rawPlan(1), ...wrong, ...wrong);
  await session.load('r1');
  for (const act of [() => session.load(), () => session.edit(['p2', 'p1'], EDITOR)]) {
    for (let i = 0; i < wrong.length; i++) {
      await act();
      assert.equal(state().plan!.version, 1);
      assert.match(state().error, /없어요/);
    }
  }
});

test('빠진 시간과 추천 여부를 0이나 거짓으로 만들지 않고, 하차지는 순서대로 놓는다', async () => {
  const { api } = server(rawPlan(1, undefined, {
    duration_seconds: undefined, is_recommended: undefined,
    stops: [{ sequence: 2, participant_ids: ['p2'] }, { sequence: 1, participant_ids: ['p1'], arrive_at: '모름', detour_seconds: null }],
  }));
  const plan = await api.readPlan('r1', 'p1');
  assert.deepEqual([plan.durationSeconds, plan.isRecommended], [null, null]);
  assert.deepEqual(plan.stops.map((stop) => [stop.ref, stop.arriveAt, stop.detourSeconds]), [['p1', null, null], ['p2', null, null]]);
});

test('순서 옮기기는 원래 배열을 바꾸지 않고 끝을 넘지 않는다', () => {
  const order = ['p1', 'p2', 'p3'];
  assert.deepEqual(moveStop(order, 0, 1), ['p2', 'p1', 'p3']);
  assert.deepEqual(moveStop(order, 0, -1), order);
  assert.deepEqual(moveStop(order, 2, 1), order);
  assert.deepEqual(order, ['p1', 'p2', 'p3']);
});

test('오류를 다음에 할 일로 나눈다', () => {
  assert.deepEqual(
    [network(), fail(503, 'X'), fail(429, 'X'), fail(401, 'X'), fail(403, 'X'), fail(404, 'X'), fail(410, 'X'), fail(409, 'X'), fail(400, 'X'), new Error('버그')].map(failureKind),
    ['retry', 'retry', 'retry', 'forbidden', 'forbidden', 'gone', 'gone', 'conflict', 'invalid', 'retry']);
});

const latest = (version = 3, changes = {}) => rawPlan(version, ['p1+p2'], {
  status: 'DRAFT', my_confirmed: true, confirmed_count: 1, total_count: 2,
  my_fare_estimate_krw: 3101, ...changes,
});

test('P06 복귀 시 일행으로 현재 경로를 읽고 본인 몫과 확인 수를 표시한다', async () => {
  const raw = latest();
  Object.assign(raw.stops[0], { fare_estimate_krw: 6201 });
  const { session, sent, state } = planScreen(raw, latest(4, { route_plan_id: 'new', my_fare_estimate_krw: null }));
  await session.load();
  assert.deepEqual(state().plan?.confirmation, { mine: true, confirmed: 1, total: 2 });
  assert.equal(state().plan?.myFareEstimateKrw, 3101);
  await session.load();
  assert.equal(state().plan?.routePlanId, 'new');
  assert.equal(state().plan?.myFareEstimateKrw, null);
  assert.deepEqual(sent.map(s => [s.method, s.path]), Array(2).fill(['GET', '/customer/groups/g1/route-plan']));
});

test('최신 경로가 없을 때만 수동 생성을 열고 오류가 나면 이전 경로도 숨긴다', async () => {
  for (const e of [fail(403, 'NOT_GROUP_MEMBER'), fail(404, 'GROUP_NOT_FOUND'), fail(409, 'ROUTE_VERSION_CONFLICT'),
    network(), latest(2), latest(3, {group_id: 'g2'}), latest(3, {confirmed_count: 2}), latest(3, {total_count: 3})]) {
    const {session, sent, state} = planScreen(latest(), e);
    await session.load();
    await session.load();
    assert.equal(state().plan, null);
    assert.ok(state().error);
    assert.equal(state().canCreate, false);
    assert.ok(sent.every(s => s.method === 'GET'));
  }
  const {session, sent, state} = planScreen(fail(404, 'ROUTE_PLAN_NOT_FOUND'));
  await session.load();
  assert.equal(state().canCreate, true);
  assert.equal(state().error, '');
  assert.equal(sent.length, 1);
});

test('늦은 조회가 확인 완료 상태나 탈퇴 결과를 덮지 않는다', async () => {
  for (const reply of [latest(4, { status: 'CONFIRMED', confirmed_count: 2 }), fail(403, 'NOT_GROUP_MEMBER')]) {
    const slow = held<unknown>();
    const { session, state } = planScreen(slow.answer, reply);
    const past = session.load();
    await session.load();
    slow.release(latest());
    await past;
    assert.equal(state().plan?.version, reply instanceof Error ? undefined : 4);
  }
});

test('일행 조회 후 순서 충돌은 일행 ID로 한 번만 조회하고 자동으로 저장하지 않는다', async () => {
  const two = { stops: rawPlan(3).stops, can_edit_stops: true };
  const {session, sent, state} = routeScreen(latest(3, two), fail(409, 'ROUTE_VERSION_CONFLICT'),
    latest(4, { ...two, route_plan_id: 'r2' }));
  await session.load();
  await session.edit(['p2', 'p1'], EDITOR);
  assert.equal(state().plan?.routePlanId, 'r2');
  assert.equal(state().error, '안내 ROUTE_VERSION_CONFLICT');
  assert.deepEqual(sent.map(s => [s.method, s.path]), [
    ['GET', '/customer/groups/g1/route-plan'], ['PATCH', '/customer/route-plans/r1/stops'], ['GET', '/customer/groups/g1/route-plan'],
  ]);
});

test('일행으로 진입하면 생성·변경·복원 뒤 각각 한 번만 최신 확인 수를 조회한다', async () => {
  const current = (v: number) => latest(v, { stops: rawPlan(v).stops, confirmed_count: 0, my_confirmed: false, can_edit_stops: true });
  const { session, state, sent } = routeScreen(fail(404, 'ROUTE_PLAN_NOT_FOUND'),
    rawPlan(1), current(1), rawPlan(2), current(2), rawPlan(3), current(3));
  await session.load();
  await session.create(6);
  assert.equal(state().plan?.confirmation?.total, 2);
  await session.edit(['p2', 'p1'], EDITOR);
  assert.equal(state().plan?.confirmation?.confirmed, 0);
  await session.restore(EDITOR);
  assert.equal(state().plan?.confirmation?.mine, false);
  assert.deepEqual(sent.map(s => s.method), ['GET', 'POST', 'GET', 'PATCH', 'GET', 'PATCH', 'GET']);
  assert.ok(sent.filter(s => s.method === 'GET').every(s => s.path === '/customer/groups/g1/route-plan'));
});

test('저장 후 조회 실패는 저장 성공과 구분하고 옛 경로 노출이나 재전송 없이 다시 조회한다', async () => {
  for (const e of [network(), fail(403, 'NOT_GROUP_MEMBER'), fail(404, 'ROUTE_PLAN_NOT_FOUND'), latest(2)]) {
    const { session, state, sent } = planScreen(fail(404, 'ROUTE_PLAN_NOT_FOUND'), rawPlan(3), e, latest(3));
    await session.load();
    await session.create(6);
    assert.equal(state().plan, null);
    assert.equal(state().canCreate, false);
    assert.match(state().error, /저장했지만/);
    await session.load();
    assert.equal(state().plan?.version, 3);
    assert.equal(state().error, '');
    assert.deepEqual(sent.map(s => s.method), ['GET', 'POST', 'GET', 'GET']);
  }
});


test('P04와 409 복귀는 분 선택을 그대로 보존하고 시각과 지난 경로를 버린다', () => {
  for (const value of [0, 5, 10]) {
    const picked = readyConditions({ groupId: 'g1', walkLimit: 8 }, value);
    assert.deepEqual(picked, { groupId: 'g1', walkLimit: 8, readyInMinutes: value });
    const old = { ...picked, routePlanId: 'old', route_plan_id: 'old', readyAt: 'old', ready_at: 'old' };
    assert.deepEqual(readyConditions(old, String(value)), picked);
  }
  for (const wrong of [null, undefined, '', '05', ' 5 ', 1, 11, false, ['0']]) {
    assert.equal(parseReadyMinutes(wrong), undefined);
    assert.throws(() => readyConditions({}, wrong));
  }
});

const confirmedPlan = (version: number) => latest(version, { status: 'CONFIRMED', confirmed_count: 2, route_plan_id: 'r' + version });

test('P06에서 전원이 확인한 현재 경로와 선택한 분을 대표에게만 전달한다', async () => {
  for (const value of [0, 5, 10]) {
    const {session, state} = planScreen(latest(), confirmedPlan(4), confirmedPlan(4));
    await session.load();
    assert.equal(canReview(state(), EDITOR, value), false);
    await session.load();
    const shown = state().plan!;
    assert.equal(canReview(state(), EDITOR, value), true);
    for (const invalid of [undefined, null, '', 3, '0.0', false]) {
      assert.equal(canReview(state(), EDITOR, invalid), false);
      assert.equal(nextConditions(shown, state(), EDITOR, invalid), null);
    }
    for (const viewer of [{}, {...EDITOR, isBeforeRequest:false}, {...EDITOR, isRepresentative:false}]) {
      assert.equal(nextConditions(shown, state(), viewer, value), null);
    }
    const opened: NextConditions[] = [];
    await session.review(shown, current => {
      const next = nextConditions(shown, current, EDITOR, value);
      if (next) opened.push(next);
    });
    assert.deepEqual(opened, [{readyInMinutes:value, routePlanId:'r4'}]);
  }
});

test('재조회 중에 버전이나 ID가 달라지거나 확인이 풀리거나 조회가 실패하면 자동으로 이동하지 않는다', async () => {
  for (const answer of [confirmedPlan(5), {...confirmedPlan(4), route_plan_id:'different'}, latest(4, {route_plan_id:'r4'}), network()]) {
    const {session, state} = planScreen(confirmedPlan(4), answer);
    await session.load();
    const shown = state().plan!;
    await session.review(shown, current => assert.equal(nextConditions(shown, current, EDITOR, 5), null));
    await session.review(shown, () => assert.fail('지난 화면'));
  }
});

// 신청 확인으로 넘어간 경로를 모은다
const opener = (opened: string[]) => (current: PlanState) => void opened.push(`${current.plan!.routePlanId}@${current.plan!.version}`);

test('신청 확인이 기다리는 사이 다른 조회가 성공해도 그 결과로 넘어가지 않는다', async () => {
  const late = [
    confirmedPlan(5), latest(4, { route_plan_id: 'r4' }), confirmedPlan(4), fail(409, 'ROUTE_VERSION_CONFLICT'), fail(403, 'NOT_GROUP_MEMBER'),
    fail(404, 'ROUTE_PLAN_NOT_FOUND'), network(),
  ];
  for (const answer of late) {
    for (const isLateFirst of [true, false]) { // 두 답 사이에 await가 없는 순서도 본다
      const slow = held<unknown>();
      const next = held<unknown>();
      const { session, state, sent } = planScreen(confirmedPlan(4), slow.answer, next.answer, confirmedPlan(4));
      await session.load();
      const opened: string[] = [];
      const reviewing = session.review(state().plan!, opener(opened));
      const reading = session.load();
      if (isLateFirst) slow.release(answer);
      next.release(confirmedPlan(4));
      await reading;
      if (!isLateFirst) slow.release(answer);
      await reviewing;
      assert.deepEqual(opened, []);
      assert.deepEqual([state().plan!.version, state().error, state().isLoading], [4, '', false]);

      await session.review(state().plan!, opener(opened)); // 다시 누르면 새 답으로 한 번 넘어간다
      assert.deepEqual([opened, sent.length], [['r4@4'], 4]);
    }
  }
});

test('늦은 신청 확인과 다시 누른 신청 확인이 모두 성공해도 한 번만 넘어간다', async () => {
  const slow = held<unknown>();
  const { session, state } = planScreen(confirmedPlan(4), slow.answer, confirmedPlan(4), confirmedPlan(4), confirmedPlan(4), confirmedPlan(4));
  await session.load();
  const opened: string[] = [];
  const past = session.review(state().plan!, opener(opened));
  await session.load();
  await session.review(state().plan!, opener(opened));
  slow.release(confirmedPlan(4));
  await past;
  await session.review(state().plan!, opener(opened)); // 화면이 바뀌기 전에 또 눌렀다
  assert.deepEqual(opened, ['r4@4']);

  session.enter(); // 돌아오면 다시 넘어갈 수 있다
  await session.load();
  await session.review(state().plan!, opener(opened));
  assert.deepEqual(opened, ['r4@4', 'r4@4']);
});

test('신청 확인을 기다리다 화면을 떠났다가 돌아와도 앞의 확인으로 넘어가지 않는다', async () => {
  const slow = held<unknown>();
  const { session, state } = planScreen(confirmedPlan(4), slow.answer, confirmedPlan(4));
  const leave = session.enter();
  await session.load();
  const past = session.review(state().plan!, () => assert.fail('떠난 화면'));
  leave();
  session.enter();
  await session.load();
  slow.release(confirmedPlan(4));
  await past;
  assert.deepEqual([state().plan!.version, state().isLoading], [4, false]);
});

test('신청 확인 답이 온 직후 어느 순간에 다시 읽거나 화면을 떠나도 두 번 넘어가거나 떠난 뒤에 넘어가지 않는다', async () => {
  for (const isLeaving of [true, false]) {
    for (const moment of MOMENTS) {
      const slow = held<unknown>();
      const { session, state } = planScreen(confirmedPlan(4), slow.answer, confirmedPlan(4));
      const leave = session.enter();
      await session.load();
      const opened: string[] = [];
      const reviewing = session.review(state().plan!, opener(opened));
      slow.release(confirmedPlan(4));
      await passMoments(moment);
      const count = opened.length;
      if (isLeaving) leave();
      const reading = isLeaving ? null : session.load();
      await reviewing;
      await reading;
      assert.equal(opened.length, count, `${isLeaving} ${moment}`);
      assert.ok(count <= 1);
    }
  }
});

test('넘어가지 못했다고 알리면 다시 누를 수 있다', async () => {
  const { session, state } = planScreen(confirmedPlan(4), confirmedPlan(4), confirmedPlan(4));
  await session.load();
  await session.review(state().plan!, () => false);
  const opened: string[] = [];
  await session.review(state().plan!, opener(opened));
  assert.deepEqual(opened, ['r4@4']);
});

test('본인 확인은 보고 있는 버전만 보내고, 저장한 뒤와 409 뒤에 일행의 최신 경로를 한 번 읽는다', async () => {
  const unconfirmed = (version: number) => latest(version, { my_confirmed: false, confirmed_count: 0 });
  const { session, state, sent } = planScreen(
    unconfirmed(3), fail(409, 'ROUTE_VERSION_CONFLICT'), unconfirmed(4), network(), rawPlan(4, ['p1+p2']), latest(4));
  await session.load();
  await session.confirm();
  assert.deepEqual([state().plan!.version, state().error, state().plan!.confirmation!.mine], [4, '안내 ROUTE_VERSION_CONFLICT', false]);
  await session.confirm(); // 끊기면 같은 키로 다시 보낸다
  assert.equal(state().error, '안내 NETWORK');
  await session.confirm();
  assert.deepEqual([state().plan!.confirmation, state().error], [{ mine: true, confirmed: 1, total: 2 }, '']);
  await session.confirm(); // 이미 확인했으면 보내지 않는다
  const path = '/customer/route-plans/r1/confirmations';
  assert.deepEqual(sent.map((one) => [one.method, one.path, one.body, one.key]), [
    ['GET', '/customer/groups/g1/route-plan', undefined, undefined], ['POST', path, { route_version: 3 }, 'k1'],
    ['GET', '/customer/groups/g1/route-plan', undefined, undefined], ['POST', path, { route_version: 4 }, 'k2'],
    ['POST', path, { route_version: 4 }, 'k2'], ['GET', '/customer/groups/g1/route-plan', undefined, undefined],
  ]);
});

test('상세는 보고 있는 ID로 읽고, 같은 버전이어도 일행의 최신 확인 수를 읽는다', async () => {
  const same = planScreen(latest(3), rawPlan(3, ['p1+p2']), latest(3, {
    duration_seconds: 400, status: 'CONFIRMED', confirmed_count: 2,
  }));
  await same.session.load();
  await same.session.detail();
  assert.deepEqual([same.state().plan!.version, same.state().plan!.durationSeconds, same.state().plan!.confirmation],
    [3, 400, { mine: true, confirmed: 2, total: 2 }]);
  assert.deepEqual(same.sent.slice(1).map(({ path }) => path), ['/customer/route-plans/r1', '/customer/groups/g1/route-plan']);

  for (const answer of [rawPlan(4, ['p1+p2']), fail(404, 'ROUTE_PLAN_NOT_FOUND')]) {
    const { session, state, sent } = planScreen(latest(3), answer, latest(4, { route_plan_id: 'r2' }));
    await session.load();
    await session.detail();
    assert.deepEqual([state().plan!.routePlanId, state().plan!.version, state().error, state().isLoading], ['r2', 4, '', false]);
    assert.equal(sent.at(-1)!.path, '/customer/groups/g1/route-plan');
  }

  const lost = planScreen(latest(3), fail(403, 'NOT_GROUP_MEMBER'));
  await lost.session.load();
  await lost.session.detail();
  assert.deepEqual([lost.state().plan, lost.state().error, lost.state().canReload, lost.state().isLoading], [null, '안내 NOT_GROUP_MEMBER', true, false]);
});

test('상세 또는 뒤따르는 최신 조회가 늦으면 새 조회의 확인 상태를 덮지 않는다', async () => {
  const fresh = latest(3, { status: 'CONFIRMED', confirmed_count: 2 });
  for (const phase of ['detail', 'latest']) {
    const slow = held<unknown>();
    const replies = phase === 'detail' ? [slow.answer] : [rawPlan(3), slow.answer];
    const { session, state, sent } = routeScreen(latest(3), ...replies, fresh);
    await session.load();
    const detail = session.detail();
    await tick();
    assert.equal(sent.length, phase === 'detail' ? 2 : 3);
    await session.load();
    slow.release(phase === 'detail' ? rawPlan(3) : latest(3));
    await detail;
    assert.deepEqual([state().plan!.version, state().plan!.confirmation!.confirmed, state().error, state().isLoading], [3, 2, '', false]);
    assert.equal(sent.length, phase === 'detail' ? 3 : 4);
  }
});

test('대표가 아니어서 만들지 못하면 만들기를 닫고 다시 불러올 수 있게 한다', async () => {
  const { session, state } = planScreen(fail(404, 'ROUTE_PLAN_NOT_FOUND'), fail(403, 'NOT_GROUP_REPRESENTATIVE'), latest(1));
  await session.load();
  await session.create(6);
  assert.deepEqual([state().canCreate, state().canReload, state().error, state().isSending], [false, true, '안내 NOT_GROUP_REPRESENTATIVE', false]);
  await session.load();
  assert.deepEqual([state().plan!.version, state().error], [1, '']);
});

test('내 참여자 ID를 몰라도 서버가 계산한 내 몫은 보이고 하차지의 이름과 시간은 숨긴다', async () => {
  const plan = await server(latest(3)).api.latestPlan('g1');
  assert.equal(plan.myFareEstimateKrw, 3101);
  assert.deepEqual(plan.stops.map((stop) => [stop.isMine, stop.name, stop.arriveAt]), [[false, null, null]]);
});

// 하차지가 두 곳이고 순서를 바꿀 수 있다는 일행 최신 조회의 답
const editable = (version: number, changes = {}) => latest(version, { stops: rawPlan(version).stops, can_edit_stops: true, ...changes });

test('일행의 최신 조회가 true라고 분명히 답한 때만 순서를 바꾼다', async () => {
  for (const can_edit_stops of [undefined, null, false, 1, 'true', {}]) {
    const { session, state, sent } = routeScreen(editable(3, { can_edit_stops }));
    await session.load();
    assert.equal(canChangePlan(state().plan!, EDITOR), false, JSON.stringify(can_edit_stops));
    await session.edit(['p2', 'p1'], EDITOR);
    await session.restore(EDITOR);
    assert.equal(sent.length, 1, JSON.stringify(can_edit_stops));
  }
  const { session, state, sent } = routeScreen(editable(3), rawPlan(4, ['p2', 'p1']), editable(4));
  await session.load();
  assert.equal(canChangePlan(state().plan!, {}), true); // 화면은 대표인지 따로 알지 못한다
  await session.edit(['p2', 'p1'], {});
  assert.deepEqual(sent[1].body, { route_version: 3, participant_ids: ['p2', 'p1'], is_reset: false });
  assert.deepEqual([state().plan!.version, canChangePlan(state().plan!, {})], [4, true]);
});

test('상세와 저장의 답에 허용이 적혀 있어도 쓰지 않는다', async () => {
  const raw = rawPlan(1, undefined, { can_edit_stops: true });
  const { api } = server(raw, raw, raw, raw, raw);
  for (const plan of [await api.readPlan('r1'), await api.createPlan('g1', 6, 'a'), await api.editStops('r1', 1, ['p2', 'p1'], 'b'),
    await api.resetStops('r1', 1, 'c'), await api.confirmPlan('r1', 1, 'd')]) assert.equal(canChangePlan(plan, EDITOR), false);

  const { session, sent } = routeScreen(raw);
  await session.load('r1');
  await session.edit(['p2', 'p1'], EDITOR);
  assert.equal(sent.length, 1);
});

test('상세 응답의 버전과 관계없이 편집 허용은 일행의 최신 조회를 따른다', async () => {
  const opened = routeScreen(editable(3), rawPlan(3), editable(3, { can_edit_stops: false }), rawPlan(4), editable(4));
  await opened.session.load();
  await opened.session.detail();
  assert.equal(canChangePlan(opened.state().plan!, {}), false);
  await opened.session.detail();
  assert.deepEqual([opened.state().plan!.version, canChangePlan(opened.state().plan!, {})], [4, true]);

  const closed = routeScreen(editable(3, { can_edit_stops: false }), rawPlan(3, undefined, { can_edit_stops: true }), editable(3, { can_edit_stops: false }));
  await closed.session.load();
  await closed.session.detail();
  assert.equal(canChangePlan(closed.state().plan!, {}), false);
});

test('상세 조회 중에는 순서 편집을 열거나 저장할 수 없고 조회가 끝나도 앞 콜백은 쓸 수 없다', async () => {
  for (const answer of [rawPlan(3), fail(503, 'DETAIL')]) {
    const slow = held<unknown>();
    const { session, state, sent } = routeScreen(editable(3), slow.answer, editable(3));
    await session.load();
    const shown = state();
    const editor = session.stopEditor(shown, EDITOR);
    assert.ok(editor?.canUse());

    const reading = session.detail();
    assert.equal(state().plan, shown.plan); // 상세 조회 중에도 목록은 보인다
    assert.equal(state().isLoading, true);
    assert.equal(session.stopEditor(shown, EDITOR), null);
    assert.equal(session.stopEditor(state(), EDITOR), null);
    assert.equal(editor.canUse(), false);
    await editor.edit(['p2', 'p1']);
    await editor.restore();
    assert.deepEqual(sent.map(({ method }) => method), ['GET', 'GET']);

    slow.release(answer);
    await reading;
    assert.equal(editor.isCurrent(), false);
    assert.equal(editor.canUse(), false);
    await editor.edit(['p2', 'p1']);
    await editor.restore();
    assert.deepEqual(sent.map(({ method }) => method), answer instanceof Error ? ['GET', 'GET'] : ['GET', 'GET', 'GET']);
    assert.ok(session.stopEditor(state(), EDITOR)?.canUse());
  }
});

test('떠난 화면의 편집 콜백은 같은 화면에 돌아오거나 다른 일행을 열어도 저장하지 않는다', async () => {
  const initial = editable(3, { group_id: 'g1' });
  const first = routeScreen(initial, initial);
  await first.session.load();
  const shown = first.state();
  const editor = first.session.stopEditor(shown, EDITOR);
  assert.ok(editor?.canUse());
  first.leave();
  assert.equal(first.session.stopEditor(shown, EDITOR), null);
  assert.equal(editor.canUse(), false);
  await editor.edit(['p2', 'p1']);
  await editor.restore();
  assert.deepEqual(first.sent.map(({ method }) => method), ['GET']);

  const leave = first.session.enter();
  assert.equal(first.state().plan, shown.plan);
  assert.equal(editor.canUse(), false);
  await editor.edit(['p2', 'p1']);
  await editor.restore();
  assert.deepEqual(first.sent.map(({ method }) => method), ['GET']);

  await first.session.load();
  assert.ok(first.session.stopEditor(first.state(), EDITOR)?.canUse());
  assert.equal(editor.canUse(), false);
  await editor.edit(['p2', 'p1']);
  await editor.restore();
  assert.deepEqual(first.sent.map(({ method }) => method), ['GET', 'GET']);

  const previous = first.session.stopEditor(first.state(), EDITOR);
  assert.ok(previous?.canUse());
  leave();
  const other = server(editable(3, { group_id: 'g2' }));
  const second = openPlan(other.api, other.sent, 'g2');
  await second.session.load();
  assert.ok(second.session.stopEditor(second.state(), EDITOR)?.canUse());
  assert.equal(second.session.stopEditor(first.state(), EDITOR), null);
  assert.equal(previous.canUse(), false);
  await previous.edit(['p2', 'p1']);
  await previous.restore();
  assert.deepEqual(first.sent.map(({ method }) => method), ['GET', 'GET']);
  assert.deepEqual(second.sent.map(({ method }) => method), ['GET']);
});

test('같은 하차지라도 계획 ID나 버전이 바뀌면 앞 순서 변경과 복원 콜백은 저장하지 않는다', async () => {
  for (const change of [{ routePlanId: 'r2' }, { version: 4 }]) {
    const { session, state, sent } = routeScreen(editable(3));
    await session.load();
    const shown = state();
    const editor = session.stopEditor(shown, EDITOR);
    assert.ok(editor?.canUse());

    const next = { ...shown.plan!, ...change };
    await session.receive(next);
    assert.equal(state().plan, next);
    assert.equal(session.stopEditor(shown, EDITOR), null);
    assert.equal(editor.canUse(), false);
    await editor.edit(['p2', 'p1']);
    await editor.restore();
    assert.deepEqual(sent.map(({ method }) => method), ['GET']);
    assert.ok(session.stopEditor(state(), EDITOR)?.canUse());
  }
});

test('첫 PATCH가 401이면 토큰 갱신 뒤 같은 화면의 같은 경로에서만 같은 키로 다시 보낸다', async () => {
  for (const operation of ['edit', 'restore'] as const) {
    for (const transition of ['stay', 'leave', 'reenter', 'other plan', 'new version'] as const) {
      const refreshing = held<void>();
      const refreshed = held<void>();
      const attempts: { body: unknown; key: string | null; auth: string | null }[] = [];
      const client = createApi({
        app: 'customer', baseUrl: 'http://test',
        store: { read: async () => null, write: async () => {} },
        fetch: async (input, init) => {
          const path = new URL(String(input)).pathname;
          if (path.endsWith('/auth/tokens')) {
            refreshing.release();
            await refreshed.answer;
            return Response.json({ data: { access_token: 'new', refresh_token: 'next' } });
          }
          if (init?.method === 'PATCH') {
            const headers = new Headers(init.headers);
            attempts.push({ body: JSON.parse(String(init.body)), key: headers.get('Idempotency-Key'), auth: headers.get('Authorization') });
            if (attempts.length === 1) return Response.json({ error: 'UNAUTHORIZED' }, { status: 401 });
            return Response.json({ data: rawPlan(4) });
          }
          return Response.json({ data: editable(attempts.length === 2 ? 4 : 3) });
        },
      });
      await client.setTokens({ access_token: 'old', refresh_token: 'first' });
      const { session, state, leave } = openPlan(createPartyApi(client.inSession(client.getSession())), []);
      await session.load();
      const writing = operation === 'edit' ? session.edit(['p2', 'p1'], EDITOR) : session.restore(EDITOR);
      await refreshing.answer;
      assert.equal(state().isSending, true);
      if (transition === 'leave' || transition === 'reenter') leave();
      if (transition === 'reenter') {
        session.enter();
        await session.load();
      }
      if (transition === 'other plan') await session.receive({ ...state().plan!, routePlanId: 'r2' });
      if (transition === 'new version') await session.receive({ ...state().plan!, version: 4 });
      const shown = state().plan;
      refreshed.release();
      await writing;
      assert.equal(state().isSending, false);
      const first = attempts[0];
      assert.equal(first.key, 'k1');
      assert.equal(first.auth, 'Bearer old');
      assert.deepEqual(attempts, transition === 'stay' ? [first, { ...first, auth: 'Bearer new' }] : [first], `${operation}: ${transition}`);
      if (transition === 'stay') assert.equal(state().plan!.version, 4);
      else assert.equal(state().plan, shown);
    }
  }
});

test('최신 조회를 기다리는 동안과 늦게 온 허용으로는 순서를 바꾸지 않는다', async () => {
  const slow = held<unknown>();
  const { session, state, sent } = routeScreen(editable(3), slow.answer, editable(4, { can_edit_stops: false }));
  await session.load();
  const late = session.load();
  assert.equal(state().plan, null);
  await session.edit(['p2', 'p1'], EDITOR);
  assert.equal(sent.length, 2);
  await session.load();
  slow.release(editable(5));
  await late;
  assert.deepEqual([state().plan!.version, canChangePlan(state().plan!, {})], [4, false]);

  // 계정이나 일행이 바뀌면 화면을 새로 만들고 앞 화면을 떠난다
  const past = held<unknown>();
  const before = routeScreen(past.answer);
  const leave = before.session.enter();
  const reading = before.session.load();
  leave();
  past.release(editable(3));
  await reading;
  await before.session.edit(['p2', 'p1'], EDITOR);
  assert.deepEqual([before.state().plan, before.sent.length], [null, 1]);
});

test('순서 변경이 409면 최신 조회의 허용을 따르고, 저장한 뒤에는 최신 조회가 끝나야 다시 바꿀 수 있다', async () => {
  const refused = routeScreen(editable(3), fail(409, 'ROUTE_NOT_EDITABLE'), editable(3, { can_edit_stops: false }));
  await refused.session.load();
  await refused.session.edit(['p2', 'p1'], {});
  assert.deepEqual([canChangePlan(refused.state().plan!, {}), refused.state().error], [false, '안내 ROUTE_NOT_EDITABLE']);
  await refused.session.edit(['p2', 'p1'], {});
  assert.deepEqual(refused.sent.map((one) => one.method), ['GET', 'PATCH', 'GET']);

  const slow = held<unknown>();
  const { session, state, sent } = routeScreen(fail(404, 'ROUTE_PLAN_NOT_FOUND'), rawPlan(1), slow.answer);
  await session.load();
  const creating = session.create(6);
  await tick();
  assert.deepEqual([state().plan, sent.length], [null, 3]);
  slow.release(editable(1));
  await creating;
  assert.equal(canChangePlan(state().plan!, {}), true);
});

test('순서를 바꿀 수 있어도 신청 확인으로 넘어가는 조건은 그대로다', async () => {
  const { session, state } = routeScreen(editable(3, { status: 'CONFIRMED', confirmed_count: 2 }));
  await session.load();
  assert.equal(canChangePlan(state().plan!, {}), true);
  assert.equal(canReview(state(), {}, 5), false);
});

test('중복 탭과 닫힌 화면의 늦은 재조회 결과는 무시한다', async () => {
  const slow = held<unknown>();
  const {session, state, sent} = planScreen(confirmedPlan(4), slow.answer);
  const leave = session.enter();
  await session.load();
  const shown = state().plan!;
  const past = session.review(shown, () => assert.fail('닫힌 화면'));
  await session.review(shown, () => assert.fail('중복 탭'));
  leave();
  slow.release(confirmedPlan(4));
  await past;
  assert.equal(sent.length, 2);
});
