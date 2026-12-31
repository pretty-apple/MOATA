import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createApi } from '../../../../packages/shared/src/api.ts';
import {
  callBody, createApply, createdCall, createVisit, isRouteConflict, newTicket, ON_SITE, payableMethod, pickMethod, recover, recoveryOf, resend, sendTicket,
} from './call.ts';
import {
  checkRoute, createFlows, forget, heldOf, pendingOf, readRideParty, readStart, reviewOf, setSent, watchFlows, type Review, type RideFlow,
} from './conditions.ts';
import { confirmHref, readRideConditions, readRidePlan, soloConditions, type RideConditions, type RidePlan } from './handoff.ts';

const plan: RidePlan = {
  origin: { name: '잠실종합운동장', address: '서울 송파구 올림픽로 25', lat: 37.5154, lng: 127.0731 },
  destination: { name: '강남역 11번 출구', address: '서울 강남구 강남대로 지하396', lat: 37.4979, lng: 127.0276 },
  pickupZone: { pickupZoneId: 'zone_b', pickupZoneName: 'B구역 · 동문' },
};
const conditions: RideConditions = {
  mode: 'EXTERNAL_POOL', taxiType: 'MEDIUM', headcount: 1, readyInMinutes: 5, waitLimitMinutes: 15,
  walkLimitMinutes: 8, detourLimitMinutes: 10, maxSize: 3, genderRule: 'SAME_GENDER',
};
const AT = '2026-12-28T13:05:00Z';
const sent = (value: unknown) => JSON.parse(JSON.stringify(value));

test('POST /calls 본문은 명세의 칸 이름을 쓰고, 없는 선택값은 보내지 않는다', () => {
  assert.deepEqual(sent(callBody(plan, conditions, 'pm_1', AT)), {
    mode: 'EXTERNAL_POOL', origin: plan.origin, destination: plan.destination, preferred_zone_id: 'zone_b', taxi_type: 'MEDIUM', headcount: 1,
    ready_at: '2026-12-28T13:05:00Z', gender_rule: 'SAME_GENDER', walk_limit_minutes: 8, wait_limit_minutes: 15, detour_limit_minutes: 10, max_size: 3,
    payment_type: 'CARD', method_id: 'pm_1',
  });
  const party = sent(callBody({ ...plan, pickupZone: null }, { ...conditions, mode: 'PARTY_ONLY', headcount: 2, groupId: 'pty_10', routePlanId: 'rtp_8' }, 'pm_1', AT));
  assert.equal('preferred_zone_id' in party, false);
  assert.deepEqual([party.group_id, party.route_plan_id], ['pty_10', 'rtp_8']);
});

test('혼자 타기는 일반 택시로 신청하고, 동승 조건과 일행을 보내지 않는다', () => {
  assert.deepEqual(sent(callBody(plan, soloConditions(2, 5), 'pm_1', AT)), {
    mode: 'SOLO', origin: plan.origin, destination: plan.destination, preferred_zone_id: 'zone_b', taxi_type: 'MEDIUM', headcount: 2,
    ready_at: '2026-12-28T13:05:00Z', wait_limit_minutes: 15, payment_type: 'CARD', method_id: 'pm_1',
  });
});

test('현장 결제는 카드 번호 없이 ON_SITE로 보낸다', () => {
  const body = sent(callBody(plan, soloConditions(1, 0), ON_SITE, AT));
  assert.equal(body.payment_type, 'ON_SITE');
  assert.equal('method_id' in body, false);
});

test('현장 결제는 지금 출발할 때만 쓸 수 있고, 카드는 언제나 쓸 수 있다', () => {
  assert.equal(payableMethod(ON_SITE, 0), ON_SITE);
  for (const ready of [5, 10]) assert.equal(payableMethod(ON_SITE, ready), '');
  for (const ready of [0, 5, 10]) assert.equal(payableMethod('pm_1', ready), 'pm_1');
});

test('등록한 카드가 없으면 현장 결제가 기본이고, 카드를 등록하고 돌아오면 기본 카드로 바뀐다', () => {
  const card = (id: string, isDefault: boolean) => ({ method_id: id, card_company: '국민', last_four: '1234', is_default: isDefault });
  assert.equal(pickMethod('', []), ON_SITE);
  assert.equal(pickMethod('', [card('pm_1', false), card('pm_2', true)]), 'pm_2');
  assert.equal(pickMethod('', [card('pm_1', false)]), 'pm_1');
  assert.equal(pickMethod('pm_1', [card('pm_1', false), card('pm_2', true)]), 'pm_1');
  assert.equal(pickMethod('pm_9', [card('pm_1', true)]), 'pm_1');
  assert.equal(pickMethod(ON_SITE, [card('pm_1', true)]), ON_SITE);
  assert.equal(pickMethod('', null), '');
});

test('주소로 넘겨받은 값으로 다시 만들어도 본문이 글자까지 같다. 그래야 재시도가 같은 멱등키를 쓴다', () => {
  const first = JSON.stringify(callBody(plan, conditions, 'pm_1', AT));
  const { params } = confirmHref(plan, conditions);
  assert.equal(JSON.stringify(callBody(readRidePlan(params)!, readRideConditions(params)!, 'pm_1', AT)), first);
  assert.notEqual(JSON.stringify(callBody(plan, conditions, 'pm_2', AT)), first);
});

test('응답의 state_version 0을 그대로 넘긴다', () => {
  assert.deepEqual(createdCall({ call_id: 'call_1001', state_version: 0 }), { callId: 'call_1001', stateVersion: 0 });
});

test('경로가 바뀐 409만 P06으로 보낸다', () => {
  const failed = (code: string) => Object.assign(new Error('거절'), { status: 409, code });
  assert.equal(isRouteConflict(failed('ROUTE_VERSION_CONFLICT')), true);
  for (const e of [failed('ACTIVE_CALL_EXISTS'), new Error('끊김'), null]) assert.equal(isRouteConflict(e), false);
});

/** answers를 차례로 답한다. 숫자는 그 상태의 오류, 0은 통신 오류다. */
function phone(...answers: (number | string)[]) {
  const times: string[] = [];
  const clock = { now: Date.parse('2026-12-28T13:00:00.900Z') };
  const apply = createApply(async (body) => {
    times.push(body.ready_at.slice(11));
    const answer = answers.shift();
    if (typeof answer === 'number') throw Object.assign(new Error('실패'), { status: answer });
    return answer;
  }, () => clock.now);
  return { times, clock, apply: (methodId = 'pm_1') => apply(plan, conditions, methodId) };
}

test('준비 시각은 신청을 누를 때 정하고, 거절된 뒤에 다시 누르면 새로 정한다', async () => {
  const { times, clock, apply } = phone(409, 'call_1');
  await assert.rejects(apply());
  clock.now += 60_000;
  assert.equal(await apply(), 'call_1');
  assert.deepEqual(times, ['13:05:00Z', '13:06:00Z']);
});

test('답을 받지 못한 신청은 시간이 지나도 같은 준비 시각으로 다시 보낸다', async () => {
  for (const lost of [0, 200, 500]) {
    const { times, clock, apply } = phone(lost, lost, 'call_1');
    await assert.rejects(apply());
    clock.now += 60_000;
    await assert.rejects(apply());
    assert.equal(await apply(), 'call_1');
    assert.deepEqual(times, ['13:05:00Z', '13:05:00Z', '13:05:00Z']);
  }
});

test('다시 보낸 신청이 400이면 접수되지 않은 것이라 새 시각으로 한 번만 더 보낸다', async () => {
  const late = phone(0, 400, 'call_1');
  await assert.rejects(late.apply());
  late.clock.now += 60_000;
  assert.equal(await late.apply(), 'call_1');
  assert.deepEqual(late.times, ['13:05:00Z', '13:05:00Z', '13:06:00Z']);

  const refused = phone(0, 400, 400);
  await assert.rejects(refused.apply());
  await assert.rejects(refused.apply());
  assert.equal(refused.times.length, 3);
});

test('처음 보낸 신청의 400과 다시 보낸 신청의 409는 자동으로 다시 보내지 않는다', async () => {
  const first = phone(400);
  await assert.rejects(first.apply());
  assert.equal(first.times.length, 1);
  const conflict = phone(0, 409);
  await assert.rejects(conflict.apply());
  await assert.rejects(conflict.apply());
  assert.equal(conflict.times.length, 2);
});

test('답을 받지 못했어도 카드를 바꾸면 새 신청이다', async () => {
  const { times, clock, apply } = phone(0, 'call_1');
  await assert.rejects(apply());
  clock.now += 60_000;
  await apply('pm_2');
  assert.deepEqual(times, ['13:05:00Z', '13:06:00Z']);
});

// ---- P07 일행끼리 타기: 확인한 경로로만 신청하고, 결과를 모르면 같은 신청만 다시 보낸다

const review: Review = {
  plan,
  conditions: {
    mode: 'PARTY_ONLY', taxiType: 'MEDIUM', headcount: 2, readyInMinutes: 5, waitLimitMinutes: 15, walkLimitMinutes: 8, detourLimitMinutes: 10,
    groupId: 'pty_10', routePlanId: 'rtp_8',
  },
  checked: { groupId: 'pty_10', participantId: 'ptc_1', participantIds: ['ptc_1', 'ptc_2'], routePlanId: 'rtp_8', version: 4 },
};
const PRESSED = Date.parse('2026-12-28T13:00:00.900Z');
const failure = (status: number, code = 'X') => Object.assign(new Error('실패'), { status, code });
const created = { call_id: 'call_1', state_version: 0 };

function sender(...answers: unknown[]) {
  const posts: string[] = [];
  const send = async (body: unknown, key: string) => {
    posts.push(`${key} ${JSON.stringify(body)}`);
    const answer = await answers.shift();
    if (answer instanceof Error) throw answer;
    return answer as typeof created;
  };
  return { posts, send };
}

test('일행끼리만 타면 우회, 성별, 최대 인원을 보내지 않는다. 경로에 저장된 우회 한도가 쓰인다', () => {
  const body = sent(callBody(plan, { ...review.conditions, genderRule: 'ANY', maxSize: 3 }, 'pm_1', AT));
  assert.deepEqual(body, {
    mode: 'PARTY_ONLY', group_id: 'pty_10', route_plan_id: 'rtp_8', origin: plan.origin, destination: plan.destination, preferred_zone_id: 'zone_b',
    taxi_type: 'MEDIUM', headcount: 2, ready_at: AT, walk_limit_minutes: 8, wait_limit_minutes: 15, payment_type: 'CARD', method_id: 'pm_1',
  });
});

test('호출 번호나 버전이 잘못된 성공은 접수됐다고 하지 않는다', () => {
  for (const wrong of [null, {}, { call_id: ' ', state_version: 0 }, { call_id: 'call_1' }, { call_id: 'call_1', state_version: -1 }, { call_id: 'call_1', state_version: '0' }]) {
    assert.throws(() => createdCall(wrong as typeof created), JSON.stringify(wrong));
  }
});

test('결과를 모르는 신청은 원래 본문과 키를 남겨, 화면을 새로 만들어도 같은 신청만 다시 보낸다', async () => {
  for (const lost of [failure(0), failure(401), failure(408), failure(429), failure(503), failure(200), {}, { call_id: 'call_1' }]) {
    const flow = createFlows(() => 1)(1);
    const { posts, send } = sender(lost, created);
    const ticket = newTicket(review, 'pm_1', 'k1', PRESSED);
    await assert.rejects(sendTicket(flow, ticket, send));
    assert.deepEqual([flow.sent!.kind, pendingOf(flow) === ticket], ['UNKNOWN', true]);
    assert.deepEqual([ticket.body.ready_at, ticket.body.method_id, ticket.checked.version], ['2026-12-28T13:05:00Z', 'pm_1', 4]);

    // 시간이 지나 다른 카드로 새로 만들어도 앞의 결과를 알기 전에는 보내지 않는다
    await assert.rejects(sendTicket(flow, newTicket(review, 'pm_2', 'k2', PRESSED + 60_000), send));
    assert.equal(posts.length, 1);

    assert.deepEqual(await sendTicket(flow, pendingOf(flow)!, send), { callId: 'call_1', stateVersion: 0 });
    assert.equal(posts[1], posts[0]);
  }
});

test('접수된 신청은 화면이 결과를 쓸 때까지 남아 있다. 떠난 화면의 답도 같은 키로 다시 받을 수 있다', async () => {
  const flow = createFlows(() => 1)(1);
  const { posts, send } = sender(created, created);
  const ticket = newTicket(review, 'pm_1', 'k1', PRESSED);
  await sendTicket(flow, ticket, send);
  assert.deepEqual([flow.sent!.kind, pendingOf(flow) === ticket], ['ACCEPTED', true]);
  await sendTicket(flow, pendingOf(flow)!, send);
  assert.equal(posts[1], posts[0]);
});

test('서버가 거절하면 잊고, 400이어도 새 시각으로 저절로 다시 보내지 않는다', async () => {
  for (const refused of [failure(400), failure(403), failure(404), failure(409, 'ROUTE_VERSION_CONFLICT'), failure(422)]) {
    const flow = createFlows(() => 1)(1);
    const { posts, send } = sender(failure(0), refused);
    const ticket = newTicket(review, 'pm_1', 'k1', PRESSED);
    await assert.rejects(sendTicket(flow, ticket, send));
    await assert.rejects(sendTicket(flow, ticket, send));
    assert.deepEqual([flow.sent!.kind, pendingOf(flow), posts.length, posts[1] === posts[0]], ['REJECTED', null, 2, true], String(refused.status));
  }
});

test('로그인이 바뀌면 확인한 경로와 미확정 신청을 버리고, 앞 로그인의 늦은 쓰기가 새 로그인에 남지 않는다', () => {
  let session = 1;
  const flows = createFlows(() => session);
  const before = flows(1);
  Object.assign(before, { start: plan, review, sent: { kind: 'UNKNOWN', ticket: newTicket(review, 'pm_1', 'k1', PRESSED), message: '' } });
  assert.equal(flows(1), before);
  session = 2;
  const after = flows(2);
  const empty = { start: null, review: null, sent: null };
  assert.deepEqual([before, after], [empty, empty]);
  before.review = review;
  flows(1).review = review;
  assert.deepEqual(flows(2), empty);
});

test('P07은 P06에서 확인한 바로 그 여정과 조건으로만 열린다', () => {
  const flow = createFlows(() => 1)(1);
  const { params } = confirmHref(plan, review.conditions);
  const open = (changes = {}) => reviewOf(flow, readRidePlan({ ...params, ...changes }), readRideConditions({ ...params, ...changes }));
  assert.equal(open(), null); // 주소를 직접 열었다
  flow.review = review;
  assert.equal(open(), review);
  for (const changes of [{ routePlanId: 'rtp_9' }, { groupId: 'pty_11' }, { headcount: '3' }, { readyInMinutes: '10' }, { waitLimitMinutes: '20' }, { originLat: '37.6' }, { pickupZoneId: 'zone_c' }]) {
    assert.equal(open(changes), null, JSON.stringify(changes));
  }
  assert.equal(reviewOf(flow, null, null), null);
});

// ---- P07을 나갔다 들어와도 하나의 신청을 이어 보고, 다시 보내기 전에 서버의 지금 상태부터 본다

function held() {
  let release: (answer?: unknown) => void = () => {};
  const answer = new Promise<unknown>((done) => (release = done));
  return { answer, release };
}

/** 접수되지 않은 채 남아 있는 일행. 확인한 경로는 review.checked와 같다 */
const WAITING = {
  hasGroup: true, groupId: 'pty_10', callId: null as string | null, isRepresentative: true, ids: ['ptc_1', 'ptc_2'], count: 0, lat: plan.origin.lat,
  routePlanId: 'rtp_8', version: 4, unconfirmed: 0, isDown: false, wait: null as Promise<unknown> | null,
};
function serverWith(changes: Partial<typeof WAITING> = {}) {
  const now = { ...WAITING, ...changes };
  const total = now.ids.length;
  const read = <T>(value: T) => async (): Promise<T> => {
    await now.wait;
    if (now.isDown) throw failure(0);
    return value;
  };
  return {
    current: read(now.hasGroup ? {
      groupId: now.groupId, participantId: 'ptc_1', isRepresentative: now.isRepresentative, mode: 'PARTY_ONLY' as const, originName: null,
      origin: { ...plan.origin, lat: now.lat }, readyAt: null,
    } : null),
    currentCall: read(now.callId),
    roster: read({
      confirmedCount: now.count || total, isRepresentative: now.isRepresentative, canManage: now.isRepresentative, myDropoff: plan.destination,
      members: now.ids.map((participantId, i) => ({
        participantId, name: null, status: 'ACCEPTED' as const, isRepresentative: i === (now.isRepresentative ? 0 : 1), isMe: i === 0, dropoffName: null,
      })),
    }),
    latestPlan: read({
      routePlanId: now.routePlanId, version: now.version, groupId: now.groupId, durationSeconds: null, myFareEstimateKrw: null, isRecommended: null, hasAllParticipants: true,
      confirmation: { mine: true, confirmed: total - now.unconfirmed, total },
      stops: [{ ref: 'a', sequence: 1, participantIds: now.ids, isMine: true, name: null, arriveAt: null, detourSeconds: null }],
    }),
  };
}

/** 신청을 보내고 답을 잃은 로그인. answers는 그다음 답이다 */
async function lostFlow(asked: Review, ...answers: unknown[]) {
  const flow = createFlows(() => 1)(1);
  flow.review = asked;
  const { posts, send } = sender(failure(0), ...answers);
  const ticket = newTicket(asked, 'pm_1', 'k1', PRESSED);
  await assert.rejects(sendTicket(flow, ticket, send));
  return { flow, posts, send, ticket };
}
const after = (seconds: number) => () => PRESSED + seconds * 1000;

test('첫 답을 기다리는 동안 다시 들어온 화면은 더 보내지 않고, 늦은 400·409·201을 같은 상태로 받는다', async () => {
  for (const [answer, kind, recovery] of [
    [failure(400, 'INVALID_REQUEST'), 'REJECTED', null], [failure(409, 'ROUTE_VERSION_CONFLICT'), 'REJECTED', 'ROUTE'], [created, 'ACCEPTED', null],
  ] as const) {
    const flow = createFlows(() => 1)(1);
    flow.review = review;
    const slow = held();
    const { posts, send } = sender(slow.answer, created);
    const seen: unknown[] = [];
    const stop = watchFlows(() => seen.push(flow.sent?.kind));
    const ticket = newTicket(review, 'pm_1', 'k1', PRESSED);
    const first = sendTicket(flow, ticket, send).catch(() => null);

    // 뒤로 갔다가 다시 들어온 화면. 같은 신청도 새 신청도 보내지 못한다
    assert.deepEqual([flow.sent!.kind, pendingOf(flow) === ticket], ['SENDING', true]);
    await assert.rejects(sendTicket(flow, ticket, send));
    await assert.rejects(sendTicket(flow, newTicket(review, 'pm_1', 'k2', PRESSED), send));
    assert.equal(await recover(serverWith(), flow, after(1)), null);
    assert.equal(await resend(serverWith(), flow, send, after(1)), null);
    assert.equal(posts.length, 1);

    slow.release(answer);
    await first;
    stop();
    assert.deepEqual(seen, ['SENDING', kind]);
    const { sent } = flow;
    if (sent?.kind === 'ACCEPTED') {
      assert.deepEqual(sent.call, { callId: 'call_1', stateVersion: 0 }); // 어느 화면이 넘어가도 같은 호출이다
      forget(flow, sent);
      assert.deepEqual([flow.sent, flow.review], [null, null]);
    } else if (sent?.kind === 'REJECTED') {
      assert.deepEqual([sent.recovery, flow.review], [recovery, recovery === 'ROUTE' ? null : review]); // 경로 충돌이면 P06에서 새로 확인해야 한다
    }
    // 옛 화면이 들고 있던 신청은 다시 나가지 않는다
    assert.equal(await resend(serverWith(), flow, send, after(1)), null);
    await assert.rejects(sendTicket(flow, ticket, send));
    assert.equal(posts.length, 1);
    // 다시 확인하고 누른 새 신청은 새 키로 나간다
    await sendTicket(flow, newTicket(review, 'pm_1', 'k3', PRESSED + 60_000), send);
    assert.deepEqual([posts.length, posts[1].startsWith('k3 '), posts[1].includes('13:06:00Z')], [2, true, true]);
  }
});

/** P06의 openReview처럼 지금 일행과 경로를 다시 읽어 확인을 새로 만든다. 값이 같아도 새 객체다 */
async function confirmAgain(changes: Partial<typeof WAITING> = {}, readyInMinutes = review.conditions.readyInMinutes): Promise<Review> {
  const server = serverWith(changes);
  const found = await readRideParty(server, plan, review.conditions);
  assert.ok(found.kind === 'READY');
  const checked = checkRoute(found.party, await server.latestPlan());
  assert.ok(checked);
  return { plan, conditions: { ...review.conditions, readyInMinutes, routePlanId: checked.routePlanId }, checked };
}

test('첫 답을 기다리는 동안 P06에서 다시 확인했어도 같은 경로면 늦은 거절이 적용되고, 거절된 뒤 새로 확인하면 신청할 수 있다', async () => {
  /** 신청 → 뒤로 → P06에서 again을 확인하고 P07에 다시 들어옴 → 늦은 거절 */
  async function rejectedAfter(again: Review, answer: Error) {
    const flow = createFlows(() => 1)(1);
    flow.review = review;
    const slow = held();
    const { posts, send } = sender(slow.answer, created);
    const ticket = newTicket(review, 'pm_1', 'k1', PRESSED);
    const first = sendTicket(flow, ticket, send).catch(() => null);
    flow.review = again;
    assert.equal(pendingOf(flow), ticket);
    slow.release(answer);
    await first;
    const { sent } = flow;
    assert.ok(sent?.kind === 'REJECTED');
    return { flow, posts, send, ticket, sent };
  }

  for (const [answer, recovery] of [
    [failure(409, 'ROUTE_VERSION_CONFLICT'), 'ROUTE'], [failure(400, 'INVALID_REQUEST'), null], [failure(422, 'INVALID_CALL_CONDITION'), 'CONDITIONS'],
  ] as const) {
    const again = await confirmAgain();
    assert.deepEqual(again.checked, review.checked);
    assert.notEqual(again.checked, review.checked);
    const { flow, posts, send, ticket, sent } = await rejectedAfter(again, answer);
    assert.equal(sent.recovery, recovery);
    assert.equal(flow.review === null, recovery === 'ROUTE'); // 경로 충돌이면 거절되기 전의 확인도 버린다
    // P07은 남은 확인이 없으면 보던 신청을 계속 보여 주고, checked가 그 신청의 것일 때 거절을 안내한다
    const shown = reviewOf(flow, plan, review.conditions) ?? ticket;
    assert.equal(sent.ticket.checked === shown.checked, true, String(recovery));
    await assert.rejects(sendTicket(flow, ticket, send));
    assert.equal(posts.length, 1);

    // 거절을 본 뒤 P06에서 새로 확인했다. 서버의 경로가 같은 번호와 버전이어도 막지 않는다
    const next = await confirmAgain();
    flow.review = next;
    assert.equal(reviewOf(flow, plan, next.conditions), next);
    assert.notEqual(sent.ticket.checked, next.checked);
    await sendTicket(flow, newTicket(next, 'pm_1', 'k2', PRESSED + 60_000), send);
    assert.deepEqual([posts.length, posts[1].startsWith('k2 '), flow.sent!.kind], [2, true, 'ACCEPTED']);
  }

  // 그사이 실제로 다른 버전을 확인했으면 늦은 거절이 그 확인을 버리거나 막지 않는다
  for (const answer of [failure(409, 'ROUTE_VERSION_CONFLICT'), failure(400)]) {
    const newer = await confirmAgain({ version: 5 });
    const { flow, sent } = await rejectedAfter(newer, answer);
    assert.equal(flow.review, newer);
    assert.notEqual(sent.ticket.checked, newer.checked);
  }

  // 같은 경로에서 준비 시간만 바꿨으면 경로 충돌은 그대로 해당하고, 앞 조건의 거절은 해당하지 않는다
  const changed = await confirmAgain({}, 10);
  assert.equal((await rejectedAfter(changed, failure(409, 'ROUTE_VERSION_CONFLICT'))).flow.review, null);
  assert.equal((await rejectedAfter(changed, failure(422, 'INVALID_CALL_CONDITION'))).flow.review, changed);
});

test('접수되지 않았는데 경로나 일행이 바뀌었으면 옛 신청을 버리고, 새로 확인한 경로로만 신청한다', async () => {
  for (const [changes, kind] of [
    [{ version: 5 }, 'ROUTE'], // 같은 ID의 순서만 바꾸고 모두 다시 확인했다. 본문에는 버전이 없어 서버는 옛 신청을 받아 준다
    [{ routePlanId: 'rtp_9', version: 5 }, 'ROUTE'], [{ unconfirmed: 1 }, 'ROUTE'], [{ isRepresentative: false }, 'ROUTE'],
    [{ ids: ['ptc_1', 'ptc_3'] }, 'ROUTE'], [{ ids: ['ptc_1', 'ptc_2', 'ptc_3'] }, 'CHANGED'], [{ ids: ['ptc_1'] }, 'ALONE'],
    [{ groupId: 'pty_11' }, 'CHANGED'], [{ lat: 37.6 }, 'CHANGED'],
  ] as const) {
    const name = JSON.stringify(changes);
    const { flow, posts, send, ticket } = await lostFlow(review, created);
    const server = serverWith(changes as Partial<typeof WAITING>);
    assert.equal(await resend(server, flow, send, after(2)), null, name);
    assert.deepEqual([posts.length, flow.sent, flow.review], [1, null, null], name);
    await assert.rejects(sendTicket(flow, ticket, send), name);

    const again = await lostFlow(review);
    assert.equal((await recover(server, again.flow, after(2)))?.kind, kind, name);
  }

  // 결과를 모르는 동안 P06에서 v5를 이미 확인하고 왔으면 그 확인은 남겨 바로 새로 신청할 수 있다
  const { flow, posts, send } = await lostFlow(review, created);
  const next: Review = { ...review, checked: { ...review.checked, version: 5 } };
  flow.review = next;
  assert.equal(await resend(serverWith({ version: 5 }), flow, send, after(2)), null);
  assert.deepEqual([pendingOf(flow), flow.review === next], [null, true]);
  await sendTicket(flow, newTicket(next, 'pm_1', 'k2', PRESSED + 60_000), send);
  assert.deepEqual([posts.length, posts[1].startsWith('k2 ')], [2, true]);
});

test('접수되지 않은 신청은 처음 고른 준비 시간에 맞을 때만 다시 보낸다. 5분, 10분 뒤에 0분이나 5분으로 접수되지 않는다', async () => {
  for (const readyInMinutes of [0, 5, 10] as const) {
    const asked: Review = { ...review, conditions: { ...review.conditions, readyInMinutes } };
    for (const seconds of [9.2, 60, 295, 300, 305, 600, 605]) {
      const { flow, posts, send, ticket } = await lostFlow(asked, created);
      assert.equal(await resend(serverWith(), flow, send, after(seconds)), null);
      // 원래 시각은 안내할 수 있게 남고, 새로 신청할 수 있게 풀린다
      assert.deepEqual([posts.length, flow.sent, pendingOf(flow), flow.review === asked], [1, { kind: 'EXPIRED', ticket }, null, true], `${readyInMinutes} ${seconds}`);
      await assert.rejects(sendTicket(flow, ticket, send));
    }
    const { flow, posts, send } = await lostFlow(asked, created);
    await resend(serverWith(), flow, send, after(9));
    assert.deepEqual([posts.length, posts[1] === posts[0], flow.sent!.kind], [2, true, 'ACCEPTED']);
  }
});

test('저장된 뒤 답을 잃었으면 진행 중인 호출부터 찾고, 일행도 호출도 없으면 늦어도 처음 본문과 키로 결과를 받는다', async () => {
  const called = await lostFlow(review);
  assert.equal(await resend(serverWith({ hasGroup: false, callId: 'call_1' }), called.flow, called.send, after(300)), null);
  assert.deepEqual([called.posts.length, called.flow.sent, called.flow.review], [1, null, null]);
  const again = await lostFlow(review);
  assert.deepEqual(await recover(serverWith({ callId: 'call_1' }), again.flow, after(1)), { kind: 'CALL', callId: 'call_1' });

  const { flow, posts, send } = await lostFlow(review, created);
  assert.equal((await recover(serverWith({ hasGroup: false }), flow, after(300)))?.kind, 'NONE');
  assert.equal(flow.sent!.kind, 'UNKNOWN'); // 확인만으로는 보내지도 잊지도 않는다
  assert.deepEqual(await resend(serverWith({ hasGroup: false }), flow, send, after(300)), { callId: 'call_1', stateVersion: 0 });
  assert.deepEqual([posts.length, posts[1] === posts[0]], [2, true]);
});

test('지금 상태를 읽지 못했거나 일행을 확인할 수 없으면 보내지 않고 처음 신청을 남겨 새 키를 막는다', async () => {
  const { flow, posts, send, ticket } = await lostFlow(review, created);
  const before = flow.sent;
  await assert.rejects(resend(serverWith({ isDown: true }), flow, send, after(300)));
  assert.equal(await resend(serverWith({ count: 1 }), flow, send, after(2)), null); // 이용할 수 없는 수락자가 있다
  assert.deepEqual([posts.length, flow.sent === before, pendingOf(flow) === ticket], [1, true, true]);
  await assert.rejects(sendTicket(flow, newTicket(review, 'pm_1', 'k2', PRESSED + 60_000), send));
  assert.equal(posts.length, 1);
});

test('두 화면이 함께 다시 보내도 한 번만 나가고, 늦은 조회가 그 결과를 덮지 않는다', async () => {
  const { flow, posts, send } = await lostFlow(review, created);
  const slow = held();
  const late = recover(serverWith({ version: 5, wait: slow.answer }), flow, after(300));
  await Promise.all([resend(serverWith(), flow, send, after(2)), resend(serverWith(), flow, send, after(2))]);
  assert.deepEqual([posts.length, flow.sent!.kind], [2, 'ACCEPTED']);
  slow.release();
  assert.equal(await late, null);
  assert.equal(flow.sent!.kind, 'ACCEPTED');
});

test('다시 보내기의 옛 조회가 늦는 동안 P06에서 같은 ID의 새 버전을 확인했으면 옛 신청을 보내지 않고 새 확인을 남긴다', async () => {
  // 옛 조회의 답. 무엇이든 새로 확인하기 전의 상태라 보내지도, 상태를 바꾸지도 않는다
  const olds: [Partial<typeof WAITING>, number][] = [[{}, 9], [{}, 300], [{ version: 3 }, 9], [{ hasGroup: false }, 9], [{ hasGroup: false, callId: 'call_9' }, 9]];
  for (const [old, seconds] of olds) {
    const name = JSON.stringify([old, seconds]);
    const { flow, posts, send, ticket } = await lostFlow(review, created);
    const before = flow.sent;
    const [slow, next] = [held(), held()];
    const late = resend(serverWith({ ...old, wait: slow.answer }), flow, send, after(seconds));

    // 뒤로 → P06에서 순서를 바꾸고 모두 확인 → 새 P07의 조회는 아직 끝나지 않았다
    const newer = await confirmAgain({ version: 5 });
    assert.equal(newer.checked.routePlanId, ticket.checked.routePlanId);
    flow.review = newer;
    const entered = recover(serverWith({ version: 5, wait: next.answer }), flow, after(seconds));

    slow.release();
    assert.equal(await late, null, name);
    assert.deepEqual([posts.length, flow.sent === before, flow.review === newer], [1, true, true], name);

    next.release();
    assert.equal((await entered)?.kind, 'ROUTE', name);
    assert.deepEqual([posts.length, pendingOf(flow), flow.review === newer], [1, null, true], name);
    await assert.rejects(sendTicket(flow, ticket, send), name);
    await sendTicket(flow, newTicket(newer, 'pm_1', 'k2', PRESSED + 60_000), send);
    assert.deepEqual([posts.length, posts[1].startsWith('k2 ')], [2, true], name);
  }
});

test('조회가 끝난 직후, 보내기 직전에 새 버전을 확인해도 옛 신청을 보내지 않는다', async () => {
  const { flow, posts, send } = await lostFlow(review, created);
  const before = flow.sent;
  const newer = await confirmAgain({ version: 5 });
  // now는 recover가 상태를 견준 뒤에 불린다. 여기서 넣은 일은 recover가 끝나고 resend가 이어지기 전에 돈다
  const now = () => {
    queueMicrotask(() => (flow.review = newer));
    return after(2)();
  };
  assert.equal(await resend(serverWith(), flow, send, now), null);
  assert.deepEqual([posts.length, flow.sent === before, flow.review === newer], [1, true, true]);
});

test('새 버전을 이미 확인했으면 옛 버전이라는 답으로는 보내지 않고, 일행이 없으면 처음 본문과 키로 결과를 받는다', async () => {
  const { flow, posts, send } = await lostFlow(review, created);
  const newer = await confirmAgain({ version: 5 });
  flow.review = newer;
  assert.equal(await resend(serverWith(), flow, send, after(2)), null);
  assert.deepEqual([posts.length, flow.sent!.kind, flow.review === newer], [1, 'UNKNOWN', true]);
  assert.deepEqual(await resend(serverWith({ hasGroup: false }), flow, send, after(300)), { callId: 'call_1', stateVersion: 0 });
  assert.deepEqual([posts.length, posts[1] === posts[0]], [2, true]);
});

test('다시 보내기를 누른 화면을 떠났으면 보내지 않고, 같은 경로를 확인하고 다시 들어온 화면에서 처음 본문과 키로 보낸다', async () => {
  for (const isConfirmedAgain of [false, true]) {
    const { flow, posts, send, ticket } = await lostFlow(review, created);
    const slow = held();
    let isHere = true;
    const late = resend(serverWith({ wait: slow.answer }), flow, send, after(2), () => isHere);
    isHere = false;
    if (isConfirmedAgain) flow.review = await confirmAgain();
    slow.release();
    assert.equal(await late, null);
    assert.deepEqual([posts.length, flow.sent!.kind, pendingOf(flow) === ticket], [1, 'UNKNOWN', true]);

    assert.deepEqual(await resend(serverWith(), flow, send, after(3), () => true), { callId: 'call_1', stateVersion: 0 });
    assert.deepEqual([posts.length, posts[1] === posts[0], flow.sent!.kind], [2, true, 'ACCEPTED']);
  }
});

test('로그인이 바뀐 뒤 온 답과 조회는 앞 로그인에도 새 로그인에도 쓰지 않는다', async () => {
  const empty = { start: null, review: null, sent: null };
  for (const answer of [created, failure(400), failure(409, 'ROUTE_VERSION_CONFLICT'), failure(0)]) {
    let session = 1;
    const flows = createFlows(() => session);
    const before = flows(1);
    before.review = review;
    const slow = held();
    const first = sendTicket(before, newTicket(review, 'pm_1', 'k1', PRESSED), sender(slow.answer).send).catch(() => null);
    session = 2;
    const next = flows(2);
    slow.release(answer);
    await first;
    assert.deepEqual([before, next], [empty, empty]);
  }

  let session = 1;
  const flows = createFlows(() => session);
  const before = flows(1);
  setSent(before, { kind: 'UNKNOWN', ticket: newTicket(review, 'pm_1', 'k1', PRESSED), message: '' });
  const slow = held();
  const { posts, send } = sender(created);
  const late = resend(serverWith({ hasGroup: false, wait: slow.answer }), before, send, after(2));
  session = 2;
  const next = flows(2);
  slow.release();
  assert.equal(await late, null);
  assert.deepEqual([before, next, posts.length], [empty, empty, 0]);
});

// ---- POST가 401을 받아 토큰을 갱신하는 사이. 실제 공유 API로 보낸다

/** 토큰이 만료된 로그인. 첫 POST는 401을 받고, refresh를 부를 때까지 갱신이 끝나지 않는다. 갱신한 뒤의 POST에는 넘겨받은 답을 준다 */
async function expiredLogin(status = 201, data: unknown = created, error: string | null = null) {
  const posts: string[] = [];
  const [asked, refreshed] = [held(), held()];
  const tokens = (n: number) => ({ access_token: `a${n}`, refresh_token: `r${n}` });
  const reply = (code: number, value: unknown, reason: string | null = null) =>
    new Response(JSON.stringify({ data: value, error: reason, message: '안내' }), { status: code });
  const api = createApi({
    app: 'customer', baseUrl: '', store: { read: async () => tokens(1), write: async () => {} },
    fetch: async (url, init) => {
      if (String(url).endsWith('/auth/tokens')) {
        asked.release();
        await refreshed.answer;
        return reply(200, tokens(2));
      }
      const headers = new Headers(init!.headers);
      posts.push(`${headers.get('Idempotency-Key')} ${init!.body}`);
      return headers.get('Authorization') === 'Bearer a2' ? reply(status, data, error) : reply(401, null, 'UNAUTHORIZED');
    },
  });
  await api.load();
  const request = api.inSession(api.getSession());
  const send = (body: unknown, idempotencyKey: string, canResend: () => boolean) =>
    request<typeof created>('POST', '/customer/calls', { body, idempotencyKey, canResend });
  return { posts, send, refreshing: asked.answer, refresh: refreshed.release };
}

/** P07에서 눌러 갱신을 기다리는 신청. isAgain이면 답을 잃은 신청을 다시 보내는 것이다. done은 성공이면 null, 실패면 그 오류다 */
async function pressed(isAgain: boolean, ...answer: Parameters<typeof expiredLogin>) {
  const wire = await expiredLogin(...answer);
  const visit = createVisit();
  const leave = visit.enter();
  const isHere = visit.press();
  let flow = createFlows(() => 1)(1);
  let ticket = newTicket(review, 'pm_1', 'k1', PRESSED);
  let sending: Promise<unknown>;
  if (isAgain) {
    ({ flow, ticket } = await lostFlow(review));
    sending = resend(serverWith(), flow, wire.send, after(2), isHere);
  } else {
    flow.review = review;
    sending = sendTicket(flow, ticket, wire.send, isHere);
  }
  const done = sending.then(() => null, (e) => e);
  await wire.refreshing;
  assert.deepEqual([wire.posts.length, flow.sent!.kind], [1, 'SENDING']);
  return { ...wire, visit, leave, flow, ticket, done };
}

test('갱신하는 동안 그대로 머물렀으면 같은 본문과 키로 한 번만 더 보낸다', async () => {
  for (const isAgain of [false, true]) {
    const { posts, refresh, flow, ticket, done } = await pressed(isAgain);
    refresh();
    assert.equal(await done, null);
    assert.deepEqual([posts.length, posts[0], posts[1]], [2, `k1 ${JSON.stringify(ticket.body)}`, posts[0]]);
    assert.equal(flow.sent!.kind, 'ACCEPTED');
  }
});

test('갱신하는 사이 화면을 떠났거나 다시 확인했으면 더 보내지 않고, 처음 신청과 최신 확인을 남긴다', async () => {
  type Pressed = Awaited<ReturnType<typeof pressed>>;
  const confirm = (changes: Partial<typeof WAITING>) => async ({ flow }: Pressed) => void (flow.review = await confirmAgain(changes));
  const cases: [string, (now: Pressed) => unknown, Partial<typeof WAITING> | null][] = [
    ['떠남', ({ leave }) => leave(), null],
    ['떠났다가 같은 화면으로 돌아옴', ({ leave, visit }) => (leave(), visit.enter()), null],
    ['같은 경로를 다시 확인', confirm({}), null],
    ['경로 버전이 바뀜', confirm({ version: 5 }), { version: 5 }],
    ['경로 ID가 바뀜', confirm({ routePlanId: 'rtp_9', version: 5 }), { routePlanId: 'rtp_9', version: 5 }],
  ];
  for (const isAgain of [false, true]) {
    for (const [what, act, moved] of cases) {
      const name = `${isAgain ? '재전송' : '첫 신청'}: ${what}`;
      const now = await pressed(isAgain);
      const { posts, refresh, flow, ticket, done, visit } = now;
      await act(now);
      const latest = flow.review;
      refresh();
      assert.equal((await done)?.code, 'NOT_RESENT', name);
      // 상태는 409여도 서버의 거절이 아니다
      assert.deepEqual([posts.length, flow.sent!.kind, pendingOf(flow) === ticket, flow.review === latest], [1, 'UNKNOWN', true, true], name);

      // 돌아온 화면에서 다시 누른다. 경로가 그대로면 처음 본문과 키로, 바뀌었으면 옛 신청을 버리고 새 확인만 남긴다
      visit.enter();
      const next = sender(created);
      const call = await resend(serverWith(moved ?? {}), flow, next.send, after(3), visit.press());
      if (moved) assert.deepEqual([call, next.posts.length, pendingOf(flow), flow.review === latest], [null, 0, null, true], name);
      else assert.deepEqual([call?.callId, next.posts, flow.sent!.kind], ['call_1', [posts[0]], 'ACCEPTED'], name);
    }
  }
});

test('다시 보내지 않은 신청도 진행 중인 호출을 찾으면 잊고, 일행이 없으면 처음 본문과 키로 결과를 받는다', async () => {
  for (const isAgain of [false, true]) {
    for (const callId of ['call_1', null]) {
      const { posts, refresh, flow, done, leave, visit } = await pressed(isAgain);
      leave();
      refresh();
      await done;
      visit.enter();
      const next = sender(created);
      const call = await resend(serverWith({ hasGroup: false, callId }), flow, next.send, after(300), visit.press());
      if (callId) assert.deepEqual([call, next.posts.length, flow.sent], [null, 0, null]);
      else assert.deepEqual([call, next.posts], [{ callId: 'call_1', stateVersion: 0 }, [posts[0]]]);
    }
  }
});

test('갱신하는 사이 신청이 바뀌었으면 옛 신청을 더 보내지 않고, 늦은 답이 새 신청의 상태를 덮지 않는다', async () => {
  for (const isAgain of [false, true]) {
    const { posts, refresh, flow, done } = await pressed(isAgain);
    forget(flow, flow.sent); // P04가 진행 중인 호출을 찾았다
    flow.review = review;
    await sendTicket(flow, newTicket(review, 'pm_1', 'k2', PRESSED + 60_000), sender(created).send);
    const newest = flow.sent;
    refresh();
    assert.equal((await done)?.code, 'NOT_RESENT');
    assert.deepEqual([posts.length, flow.sent === newest, newest!.kind], [1, true, 'ACCEPTED']);
  }
});

test('갱신한 뒤 서버가 준 409는 그대로 거절이다', async () => {
  for (const isAgain of [false, true]) {
    const { posts, refresh, flow, done } = await pressed(isAgain, 409, null, 'ROUTE_VERSION_CONFLICT');
    refresh();
    assert.equal((await done)?.code, 'ROUTE_VERSION_CONFLICT');
    const { sent } = flow;
    assert.ok(sent?.kind === 'REJECTED');
    assert.deepEqual([posts.length, sent.recovery, flow.review, pendingOf(flow)], [2, 'ROUTE', null, null]);
  }
});

test('누른 때부터 떠나지 않았을 때만 같은 방문이다', () => {
  const visit = createVisit();
  assert.equal(visit.press()(), false); // 아직 들어오지 않았다
  const leave = visit.enter();
  const first = visit.press();
  assert.equal(first(), true);
  leave();
  assert.equal(first(), false);
  visit.enter();
  const second = visit.press();
  leave(); // 지난 방문을 두 번 끝내도 지금 방문은 그대로다
  assert.deepEqual([first(), second()], [false, true]);
});

// ---- P04를 열 때 무엇이 먼저인지

const PREFERENCES = { walk_limit_minutes: 8, wait_limit_minutes: 15, detour_limit_minutes: 10, max_size: 3 };
const SAVED = { walkLimitMinutes: 8, waitLimitMinutes: 15, detourLimitMinutes: 10, maxSize: 3 };
/** 기본 동승 조건 조회가 503이면 isDown이다 */
function openStart(flow: RideFlow, changes: Partial<typeof WAITING>, isDown: boolean) {
  return readStart(serverWith(changes), flow, async () => {
    if (isDown) throw failure(503);
    return PREFERENCES as Awaited<ReturnType<Parameters<typeof readStart>[2]>>;
  });
}

test('P04는 결과를 모르는 신청이 있으면 기본 조건을 읽지 못해도 그 신청을 이어 주고, 진행 중인 호출이 있으면 그 호출이 먼저다', async () => {
  for (const isDown of [false, true]) {
    for (const changes of [{}, { hasGroup: false }]) {
      const { flow, ticket } = await lostFlow(review);
      const { check } = await openStart(flow, changes, isDown);
      const found = heldOf(flow, check);
      assert.equal(found, ticket);
      const { params } = confirmHref(found!.plan, found!.conditions);
      assert.deepEqual([readRidePlan(params), readRideConditions(params)?.routePlanId], [plan, 'rtp_8']);
      await assert.rejects(sendTicket(flow, newTicket(review, 'pm_1', 'k2', PRESSED), sender(created).send)); // 새 신청은 여전히 막힌다
    }
    const { flow } = await lostFlow(review);
    const { check, saved } = await openStart(flow, { callId: 'call_1' }, isDown);
    assert.deepEqual([check, saved, heldOf(flow, check), flow.sent], [{ kind: 'CALL', callId: 'call_1' }, null, null, null]);
  }
});

test('P04는 남은 신청이 없으면 기본 조건까지 읽어야 열리고, 일행을 읽지 못하면 신청을 남긴 채 다시 시도하게 한다', async () => {
  const refused = await lostFlow(review, failure(400));
  await assert.rejects(sendTicket(refused.flow, refused.ticket, refused.send));
  for (const flow of [createFlows(() => 1)(1), refused.flow]) {
    await assert.rejects(openStart(flow, {}, true), { status: 503 });
    const { check, saved } = await openStart(flow, {}, false);
    assert.deepEqual([check.kind, saved, heldOf(flow, check)], ['READY', SAVED, null]);
  }

  const { flow, ticket } = await lostFlow(review);
  await assert.rejects(openStart(flow, { isDown: true }, false));
  assert.deepEqual([pendingOf(flow) === ticket, heldOf(flow, undefined)], [true, null]);

  // 접수된 호출이 이미 끝났으면 잊고 새 조건을 고른다
  const done = await lostFlow(review, created);
  await sendTicket(done.flow, done.ticket, done.send);
  assert.deepEqual([(await openStart(done.flow, { hasGroup: false }, false)).saved, done.flow.sent], [SAVED, null]);
});

test('거절 이유마다 고칠 곳이 다르다', () => {
  for (const [error, recovery] of [
    [failure(409, 'ROUTE_VERSION_CONFLICT'), 'ROUTE'], [failure(422, 'INVALID_CALL_CONDITION'), 'CONDITIONS'], [failure(404, 'PAYMENT_METHOD_NOT_FOUND'), 'CARD'],
    [failure(409, 'ACTIVE_CALL_EXISTS'), 'CALL'], [failure(409, 'UNPAID_SHARE_EXISTS'), 'UNPAID'], [failure(400, 'INVALID_REQUEST'), null], [new Error('끊김'), null],
  ] as const) assert.equal(recoveryOf(error), recovery);
});
