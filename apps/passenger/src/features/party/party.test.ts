import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createApi } from '../../../../packages/shared/src/api.ts';
import {
  NOT_READY, acceptBlockers, acceptBody, canChangePlan, checkReady, createDetailSession, createGroupSession, createMemories,
  createPartyApi, createPartySession, createPlanSession, createResponseSession, failureKind, firstMobile, isMobile, moveStop, newMemory,
  readEligibility, readinessFor, timeInput, timeText, toReadyAt, unsureAnswer,
  type DetailState, type GroupBody, type GroupState, type Membership, type PartyApi, type PartyState, type Plan,
  type PlanState, type Readiness, type Request, type ResponseState, type Viewer,
} from './api.ts';
import { canReview, nextConditions, type NextConditions } from './readiness.ts';
import {
  canAgree, checkRoute, choiceOf, conditionsOf, consentProblem, createConsent, isSameRide, othersToAgree, readConfirm, readParty, readPartyConditions,
  readRideParty, readSaved, type Party, type Review,
} from '../ride-request/conditions.ts';
import { confirmHref, type RideRoute } from '../ride-request/handoff.ts';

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
  assert.deepEqual(state().invitation, { invitationId: 'inv_p2', expiresAt: '2026-12-28T03:10:00Z', phone: PHONE, url: null });
  assert.equal(state().notice, '초대를 만들었어요.');
  await session.invite(PHONE); // 결과를 받은 뒤 같은 번호는 새 초대다
  assert.equal(state().invitation!.invitationId, 'inv_p3');
  const posts = sent.filter((one) => one.method === 'POST');
  assert.deepEqual(posts.map((one) => [one.key, one.body]), [
    ['k1', { channel: 'PHONE', phone: PHONE }], ['k2', { channel: 'PHONE', phone: '01099998888' }],
    ['k1', { channel: 'PHONE', phone: PHONE }], ['k3', { channel: 'PHONE', phone: PHONE }]]);
});

test('전에 같이 탄 사람은 번호 없이 참여 번호로 초대하고 이름을 보여 준다', async () => {
  const { sent, session, state } = routed(reads(2, {
    [`POST ${INVITE}`]: [{ ...phoneInvitation(2), invite_url: 'moata-passenger://invitations/inv_p2' }],
    [`GET ${CURRENT}`]: Array(5).fill(FOUND), [`GET ${ROSTER}`]: [rawRoster(rawMember(1)), pendingRoster(2)],
  }));
  await session.load();
  await session.invite({ participantId: 'ptc_old', name: '김도현' });
  assert.deepEqual(sent.find((one) => one.method === 'POST')!.body, { channel: 'COMPANION', participant_id: 'ptc_old' });
  assert.deepEqual(state().invitation, {
    invitationId: 'inv_p2', expiresAt: '2026-12-28T03:10:00Z', name: '김도현', url: 'moata-passenger://invitations/inv_p2' });
});

test('전에 같이 탄 사람의 답에서 이름과 참여 번호만 읽는다', async () => {
  const { api } = server({ items: [{ participant_id: 'ptc_1', display_name: '김도현', phone: '01000000000' }, { participant_id: 'ptc_2', display_name: null }, null] });
  assert.deepEqual(await api.companions(), [{ participantId: 'ptc_1', name: '김도현' }]);
});

test('연락처의 여러 번호에서 010 번호만 고른다', () => {
  assert.equal(firstMobile(['02-123-4567', '+82 10-1234-5678', '01099998888']), '01012345678');
  assert.equal(firstMobile(['+82 (0)10 1234 5678']), '01012345678');
  for (const numbers of [[], ['02-123-4567'], ['+1 010 1234 5678']]) assert.equal(firstMobile(numbers), null);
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


const confirmedPlan = (version: number) => latest(version, { status: 'CONFIRMED', confirmed_count: 2, route_plan_id: 'r' + version });

test('P06에서 전원이 확인한 현재 경로를 대표에게만 전달한다', async () => {
  const {session, state} = planScreen(latest(), confirmedPlan(4), confirmedPlan(4));
  await session.load();
  assert.equal(canReview(state(), EDITOR), false);
  await session.load();
  const shown = state().plan!;
  assert.equal(canReview(state(), EDITOR), true);
  for (const viewer of [{}, {...EDITOR, isBeforeRequest:false}, {...EDITOR, isRepresentative:false}]) {
    assert.equal(nextConditions(shown, state(), viewer), null);
  }
  const opened: NextConditions[] = [];
  await session.review(shown, current => {
    const next = nextConditions(shown, current, EDITOR);
    if (next) opened.push(next);
  });
  assert.deepEqual(opened, [{routePlanId:'r4'}]);
});

test('재조회 중에 버전이나 ID가 달라지거나 확인이 풀리거나 조회가 실패하면 자동으로 이동하지 않는다', async () => {
  for (const answer of [confirmedPlan(5), {...confirmedPlan(4), route_plan_id:'different'}, latest(4, {route_plan_id:'r4'}), network()]) {
    const {session, state} = planScreen(confirmedPlan(4), answer);
    await session.load();
    const shown = state().plan!;
    await session.review(shown, current => assert.equal(nextConditions(shown, current, EDITOR), null));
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
  assert.equal(canReview(state(), {}), false);
});

// ---- P04 · P06 · P07: 지금 일행으로 신청할 수 있는지

const START = { name: '가역', address: '서울 가로 1', lat: 37.51, lng: 127.07 };
const RIDE: RideRoute = { origin: START, destination: PLACE };
const SAVED = { taxi_type: 'MEDIUM', gender_rule: 'SAME_GENDER', walk_limit_minutes: 8, wait_limit_minutes: 10, detour_limit_minutes: 10, max_size: 3 };
const LATEST = '/customer/groups/g1/route-plan';
const ofRide = (changes = {}, mine: Membership = MINE) => rawCurrent(mine, { origin: START, ...changes });
const two = () => rawRoster(rawMember(1, { dropoff: PLACE }), rawMember(2));

function asking(current: unknown, roster: unknown = two(), changes: Record<string, unknown[]> = {}) {
  const routes: Record<string, unknown[]> = { [CURRENT]: [current, current], [CURRENT_CALL]: [null], [ROSTER]: [roster], ...changes };
  const paths: string[] = [];
  const request = (async (_: string, path: string) => {
    paths.push(path);
    assert.ok(routes[path]?.length, `준비하지 않은 요청: ${path}`);
    const answer = routes[path].shift();
    if (answer instanceof Error) throw answer;
    return answer;
  }) as Request;
  return { api: createPartyApi(request), paths };
}

async function partyOf(...given: Parameters<typeof asking>): Promise<Party> {
  const found = await readParty(asking(...given).api);
  assert.ok(found.kind === 'READY', found.kind);
  return found.party;
}

test('실제 수락자가 2~3명인 일행끼리 타기만 신청할 수 있다', async () => {
  const party = await partyOf(ofRide());
  assert.deepEqual([party.acceptedIds, party.isRepresentative, party.route, party.pendingCount], [['p1', 'p2'], true, { origin: START, destination: PLACE }, 0]);
  const waiting = { ...rawRoster(rawMember(1, { dropoff: PLACE }), rawMember(2), rawMember(3, { invite_status: 'PENDING' })), confirmed_count: 2 };
  assert.deepEqual([(await partyOf(ofRide(), waiting)).acceptedIds.length, (await partyOf(ofRide(), waiting)).pendingCount], [2, 1]);

  const me = rawMember(1, { dropoff: PLACE });
  for (const [kind, current, roster] of [
    ['NONE', null, two()],
    ['ALONE', ofRide(), rawRoster(me)],
    ['ALONE', ofRide(), { ...rawRoster(me, rawMember(2, { invite_status: 'PENDING' })), confirmed_count: 1 }],
    ['UNSURE', ofRide(), rawRoster(me, rawMember(2, { role: 'REPRESENTATIVE' }))],
    ['UNSURE', ofRide(), rawRoster(rawMember(1, { dropoff: PLACE, role: 'MEMBER' }), rawMember(2))],
    ['UNSURE', ofRide(), { ...two(), confirmed_count: 1 }], // 이용할 수 없는 수락자가 있다
    ['UNSURE', ofRide(), rawRoster(me, rawMember(2), rawMember(2))],
    ['UNSURE', ofRide(), rawRoster(me, rawMember(2), rawMember(3), rawMember(4))],
    ['UNSURE', ofRide({ origin: null }), two()],
    ['UNSURE', ofRide(), rawRoster(rawMember(1), rawMember(2))], // 내 하차지가 없다
  ] as const) assert.equal((await readParty(asking(current, roster).api)).kind, kind, JSON.stringify([kind, roster]));
});

test('진행 중인 호출이 있으면 그 호출로 보내고, 읽지 못했거나 읽는 사이 바뀌었으면 일행이 없다고 하지 않는다', async () => {
  const called = asking(null, two(), { [CURRENT_CALL]: [rawCall] });
  assert.deepEqual(await readParty(called.api), { kind: 'CALL', callId: 'c1' });
  assert.deepEqual(called.paths, [CURRENT, CURRENT_CALL]);
  for (const path of [CURRENT, CURRENT_CALL, ROSTER]) await assert.rejects(readParty(asking(ofRide(), two(), { [path]: [network()] }).api));
  for (const last of [null, ofRide({ group_id: 'g2' }), ofRide({ role: 'MEMBER' })]) {
    await assert.rejects(readParty(asking(null, two(), { [CURRENT]: [ofRide(), last] }).api), /일행이 바뀌었어요/);
  }
});

test('구성원도 경로를 보러 갈 수 있지만 대표의 위치와 견주지 않고 남의 하차지를 읽지 않는다', async () => {
  const secret = { name: '남의 집', address: '서울 비밀로 3', lat: 37.4, lng: 127.1 };
  const party = await partyOf(ofRide({}, { groupId: 'g1', participantId: 'p2' }), rawRoster(rawMember(1, { dropoff: secret }), rawMember(2, { dropoff: PLACE })));
  assert.deepEqual([party.isRepresentative, party.route, isSameRide(party, RIDE)], [false, null, true]);
  assert.doesNotMatch(JSON.stringify(party), /비밀로|남의 집/);
  assert.equal(checkRoute(party, await server(confirmedPlan(4)).api.latestPlan('g1', 'p2')), null); // 신청으로는 넘어가지 못한다
});

test('대표의 두 위치는 위도와 경도가 각각 1e-6도 안에서 같아야 한다', async () => {
  const party = await partyOf(ofRide());
  for (const [delta, isSame] of [[0, true], [0.9e-6, true], [-0.9e-6, true], [1.1e-6, false], [-1.1e-6, false]] as const) {
    for (const end of ['origin', 'destination'] as const) {
      for (const axis of ['lat', 'lng'] as const) {
        const moved = { ...RIDE, [end]: { ...RIDE[end], [axis]: RIDE[end][axis] + delta } };
        assert.equal(isSameRide(party, moved), isSame, `${end} ${axis} ${delta}`);
      }
    }
  }
});

test('이번에 고른 값이 저장된 값보다 먼저고, 저장된 값이 빠지거나 틀리면 기본값으로 채우지 않는다', async () => {
  const saved = readSaved(SAVED);
  assert.deepEqual(choiceOf(saved, {}), { walkLimitMinutes: 8, waitLimitMinutes: 10, detourLimitMinutes: 10 });
  const party = await partyOf(ofRide());
  assert.deepEqual(conditionsOf(party, choiceOf(saved, { detourLimitMinutes: 3 })), {
    mode: 'PARTY_ONLY', taxiType: 'MEDIUM', headcount: 2, groupId: 'g1', walkLimitMinutes: 8, waitLimitMinutes: 10, detourLimitMinutes: 3,
  });
  for (const [wait, isRight] of [[5, true], [10, true], [15, true], [20, true], [7, false]] as const) {
    assert.equal(conditionsOf(party, choiceOf(saved, { waitLimitMinutes: wait })) !== null, isRight, `${wait}`);
  }
  for (const name of ['walk_limit_minutes', 'wait_limit_minutes', 'detour_limit_minutes', 'max_size']) {
    for (const value of [null, undefined, 4, '8']) assert.throws(() => readSaved({ ...SAVED, [name]: value } as typeof SAVED), /확인할 수 없어요/, `${name} ${value}`);
  }
});

test('P06은 일행, 인원, 위치가 넘겨받은 조건과 다르면 경로를 열지 않는다', async () => {
  const conditions = conditionsOf(await partyOf(ofRide()), choiceOf(readSaved(SAVED), {}))!;
  const kindOf = async (plan: RideRoute, changes = {}) => (await readRideParty(asking(ofRide()).api, plan, { ...conditions, ...changes })).kind;
  assert.equal(await kindOf(RIDE), 'READY');
  assert.equal(await kindOf(RIDE, { groupId: 'g2' }), 'CHANGED');
  assert.equal(await kindOf(RIDE, { headcount: 3 }), 'CHANGED');
  assert.equal(await kindOf({ ...RIDE, origin: { ...START, lat: 37.6 } }), 'CHANGED');
});

test('P07은 일행 모두가 확인한 그 경로의 그 버전일 때만 신청을 연다', async () => {
  const party = await partyOf(ofRide());
  const checked = checkRoute(party, await server(confirmedPlan(4)).api.latestPlan('g1', 'p1'))!;
  assert.deepEqual(checked, { groupId: 'g1', participantId: 'p1', participantIds: ['p1', 'p2'], routePlanId: 'r4', version: 4 });
  const conditions = { ...conditionsOf(party, choiceOf(readSaved(SAVED), {}))!, routePlanId: 'r4' };
  const review: Review = { plan: RIDE, conditions, checked };
  const read = (route: unknown, current: unknown = ofRide(), roster: unknown = two()) => readConfirm(asking(current, roster, { [LATEST]: [route] }).api, review);

  assert.equal((await read(confirmedPlan(4))).kind, 'READY');
  const others = { stops: rawPlan(4, ['p1+p3']).stops };
  for (const route of [
    { ...confirmedPlan(5), route_plan_id: 'r4' }, // 같은 ID라도 버전이 올라갔다
    confirmedPlan(5), latest(4, { route_plan_id: 'r4' }), { ...confirmedPlan(4), ...others }, fail(404, 'ROUTE_PLAN_NOT_FOUND'), fail(409, 'ROUTE_VERSION_CONFLICT'),
  ]) assert.equal((await read(route)).kind, 'ROUTE', JSON.stringify(route));
  await assert.rejects(read(network())); // 읽지 못한 것은 바뀐 것이 아니다
  assert.equal((await read(null, null)).kind, 'NONE');
  assert.equal((await read(null, ofRide(), rawRoster(rawMember(1, { dropoff: PLACE }), rawMember(2), rawMember(3)))).kind, 'CHANGED');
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

// ---- 다른 일행과 함께 타기: 본인 동의

const CONSENT = '/customer/groups/g1/pool-consent';
const ofPool = (mine: Membership = MINE) => ofRide({ mode: 'EXTERNAL_POOL' }, mine);
const poolRoster = (agreed: unknown[], version: unknown = 2) => ({
  ...rawRoster(...agreed.map((is_pool_agreed, i) => rawMember(i + 1, { dropoff: i ? null : PLACE, is_pool_agreed }))), route_version: version,
});
const agreedAnswer = (changes = {}) => ({ group_id: 'g1', participant_id: 'p1', route_version: 2, is_pool_agreed: true, ...changes });
const SAVED_POOL = readSaved(SAVED);

test('구성원 조회에서 일행의 버전과 각자의 동의를 읽고, 모르는 값을 동의로 보지 않는다', async () => {
  const found = await server(poolRoster([true, false])).api.roster(MINE);
  assert.deepEqual([found.routeVersion, found.members.map((one) => one.isPoolAgreed)], [2, [true, false]]);
  for (const value of [null, undefined, 'true', 1]) assert.equal((await server(poolRoster([value])).api.roster(MINE)).members[0].isPoolAgreed, null, `${value}`);
  for (const version of [null, undefined, 0, 1.5, '2']) assert.equal((await server({ ...poolRoster([true]), route_version: version }).api.roster(MINE)).routeVersion, null, `${version}`);
});

test('동의는 본 버전과 true만 보내고, 그 답이 내 동의가 아니면 저장됐다고 하지 않는다', async () => {
  const right = server(agreedAnswer());
  await right.api.agreePool(MINE, 2, 'k1');
  assert.deepEqual(right.sent, [{ method: 'POST', path: CONSENT, body: { route_version: 2, is_pool_agreed: true }, key: 'k1' }]);
  for (const changes of [{ group_id: 'g2' }, { participant_id: 'p2' }, { route_version: 3 }, { is_pool_agreed: false }]) {
    await assert.rejects(server(agreedAnswer(changes)).api.agreePool(MINE, 2, 'k1'), /확인하지 못했어요/, JSON.stringify(changes));
  }
});

test('다른 일행과 함께 타기는 대표 혼자나 두 명까지 열고, 동의를 기다리는 사람을 알려 준다', async () => {
  const alone = await partyOf(ofPool(), poolRoster([false]));
  assert.deepEqual([alone.mode, alone.acceptedIds, alone.routeVersion, canAgree(alone), othersToAgree(alone)], ['EXTERNAL_POOL', ['p1'], 2, true, []]);
  const pair = await partyOf(ofPool(), poolRoster([true, false]));
  assert.deepEqual([canAgree(pair), othersToAgree(pair)], [false, ['회원2']]);
  const both = await partyOf(ofPool(), poolRoster([true, true]));
  assert.deepEqual([canAgree(both), othersToAgree(both)], [false, []]);
  const only = await partyOf(ofRide(), two());
  assert.deepEqual([only.mode, canAgree(only), othersToAgree(only)], ['PARTY_ONLY', false, []]);

  for (const roster of [poolRoster([true, true, true]), poolRoster([true, null]), poolRoster([true], null)]) {
    assert.equal((await readParty(asking(ofPool(), roster).api)).kind, 'UNSURE', JSON.stringify(roster));
  }
});

test('답을 잃은 동의는 다시 눌렀을 때 같은 키로 보내고, 일행이 바뀌면 누르기 전에는 보내지 않고 새 키를 쓴다', async () => {
  const conflict = fail(409, 'ROUTE_VERSION_CONFLICT');
  const { api, sent } = server(network(), conflict, agreedAnswer({ route_version: 3 }));
  const agree = createConsent(api, newKeys());
  const before = await partyOf(ofPool(), poolRoster([false]));
  await assert.rejects(agree(before));
  await assert.rejects(agree(before), (e) => e === conflict);
  assert.equal(sent.length, 2);
  await agree(await partyOf(ofPool(), poolRoster([false], 3)));
  assert.deepEqual(sent.map((one) => one.body.route_version), [2, 2, 3]);
  assert.equal(sent[0].key, sent[1].key);
  assert.notEqual(sent[1].key, sent[2].key);
});

test('동의할 수 없는 이유는 혼자일 때와 일행이 있을 때를 나눠 알려 준다', async () => {
  const alone = await partyOf(ofPool(), poolRoster([false]));
  const pair = await partyOf(ofPool(), poolRoster([false, true]));
  const refused = fail(403, 'POOL_NOT_ELIGIBLE');
  assert.match(consentProblem(refused, alone)!, /본인 확인/);
  assert.doesNotMatch(consentProblem(refused, alone)!, /성별/);
  assert.match(consentProblem(refused, pair)!, /본인 확인.*성별/);
  assert.match(consentProblem(fail(409, 'ROUTE_VERSION_CONFLICT'), pair)!, /다시 동의/);
  for (const e of [network(), fail(403, 'PHONE_VERIFICATION_REQUIRED'), new Error('끊김')]) assert.equal(consentProblem(e, pair), null);
});

test('함께 타기 조건은 같은 성별과 최대 인원을 담고 주소로 넘겨도 그대로며, 다른 팀이 탈 자리가 없으면 만들지 않는다', async () => {
  const alone = await partyOf(ofPool(), poolRoster([true]));
  const pair = await partyOf(ofPool(), poolRoster([true, true]));
  const choice = choiceOf(SAVED_POOL, {});
  const conditions = conditionsOf(alone, choice, 3)!;
  assert.deepEqual(conditions, {
    mode: 'EXTERNAL_POOL', taxiType: 'MEDIUM', headcount: 1, groupId: 'g1', genderRule: 'SAME_GENDER', maxSize: 3, walkLimitMinutes: 8, waitLimitMinutes: 10, detourLimitMinutes: 10,
  });
  const { params } = confirmHref(RIDE, conditions);
  assert.deepEqual({ ...readPartyConditions(params) }, { ...conditions, routePlanId: undefined });
  for (const changes of [{ headcount: '3' }, { maxSize: '1' }, { maxSize: '4' }, { genderRule: 'ANY' }, { groupId: '' }]) {
    assert.equal(readPartyConditions({ ...params, ...changes }), null, JSON.stringify(changes));
  }
  assert.equal(conditionsOf(alone, choice, 2)!.maxSize, 2);
  assert.equal(conditionsOf(pair, choice, 2), null);
  const member = await partyOf(ofPool({ groupId: 'g1', participantId: 'p2' }), {
    ...rawRoster(rawMember(1, { is_pool_agreed: true }), rawMember(2, { dropoff: PLACE, is_pool_agreed: true })), route_version: 2,
  });
  assert.equal(conditionsOf(member, choice, 2)!.maxSize, 3);
});

test('P07은 모두 동의했을 때만 신청을 열고, 방식이 달라졌으면 조건부터 다시 확인한다', async () => {
  const party = await partyOf(ofPool(), poolRoster([true, true]));
  const checked = checkRoute(party, await server(confirmedPlan(4)).api.latestPlan('g1', 'p1'))!;
  const conditions = { ...conditionsOf(party, choiceOf(SAVED_POOL, {}), 3)!, routePlanId: 'r4' };
  const read = async (current: unknown, roster: unknown, route: unknown = confirmedPlan(4)) =>
    (await readConfirm(asking(current, roster, { [LATEST]: [route] }).api, { plan: RIDE, conditions, checked })).kind;
  assert.equal(await read(ofPool(), poolRoster([true, true])), 'READY');
  assert.equal(await read(ofPool(), poolRoster([false, true])), 'CONSENT');
  assert.equal(await read(ofPool(), poolRoster([true, false])), 'CONSENT');
  assert.equal(await read(ofPool(), poolRoster([true, false]), confirmedPlan(5)), 'ROUTE');
  assert.equal(await read(ofRide(), two()), 'CHANGED');
});
