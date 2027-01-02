import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import { createDuty } from '../shift/duty.ts';
import { canAnswer, changeOf, consentText, createChange, watchOf, withRo, type Change } from './change.ts';

const NOW = Date.parse('2026-12-30T07:00:00Z');
const place = (id: string, name: string, bay_name: string) => ({ pickup_zone_id: id, name, bay_id: `${id}-1`, bay_name, lat: 37.5, lng: 127 });
const CHANGE: Change = {
  proposal_id: 'PC-1', version: 1, attempt_no: 1, reason: 'ZONE_CLOSED', current: place('A', '가 구역', '2번 칸'), pickup: place('B', '나 구역', '3번 칸'),
  pickup_at: '2026-12-30T07:10:00Z', respond_by: '2026-12-30T07:00:45Z', decision: null, consent: { required_count: 2, waiting_count: 1 },
};
const TRIP = { trip_id: 'T-1', proposal_id: 'PR-5', status: 'ASSIGNED', stops: [], pickup: CHANGE.current };
const DUE = Date.parse(CHANGE.respond_by);
const settle = async () => {
  for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 0));
};
const lost = () => new ApiError(0, 'NETWORK', '인터넷 연결을 확인해 주세요.');

async function setup(change: Change | null = CHANGE) {
  const server = {
    current: { shift_id: 'S1', server_time: '', duty_status: 'ASSIGNED', state_version: 5, pending_request: null, trip: TRIP as object | null, pickup_change: change },
    now: NOW as number | null, sent: [] as { path: string; body: unknown; key?: string }[], onPost: (async () => ({})) as () => Promise<unknown>,
  };
  const request = (async (method: string, path: string, options: { body?: unknown; idempotencyKey?: string } = {}) => {
    if (method === 'POST') {
      server.sent.push({ path, body: options.body, key: options.idempotencyKey });
      return server.onPost();
    }
    return structuredClone(path === '/driver/auth/me' ? { driver_id: 'D1', shift: { shift_id: 'S1', duty_status: 'ASSIGNED' } } : server.current);
  }) as never;
  const duty = createDuty(request);
  let keys = 0;
  const store = createChange({ duty, request, now: () => server.now, newKey: () => `key-${++keys}`, wait: async () => {} });
  duty.open();
  await duty.load();
  const next = (over: object) => (server.current = { ...server.current, state_version: server.current.state_version + 1, ...over });
  return { server, duty, store, next };
}

test('온전히 온 변경안만 보여 주고, 운행이 시작됐거나 배정이 없으면 보여 주지 않는다', async () => {
  const { duty } = await setup();
  const { current } = duty.get();
  assert.equal(changeOf(current)?.proposal_id, 'PC-1');
  assert.equal(changeOf(null), null);
  assert.equal(changeOf({ ...current!, trip: null }), null);
  assert.equal(changeOf({ ...current!, trip: { ...TRIP, status: 'IN_PROGRESS' } }), null);
  for (const broken of [{ proposal_id: '' }, { version: 0 }, { attempt_no: null }, { respond_by: '' }, { pickup: null }, { current: null }, { consent: null }])
    assert.equal(changeOf({ ...current!, pickup_change: { ...CHANGE, ...broken } } as never), null, JSON.stringify(broken));
});

test('마감 정각부터, 시각을 모를 때, 이미 답한 뒤에는 답할 수 없다', () => {
  assert.equal(canAnswer(CHANGE, NOW), true);
  assert.equal(canAnswer(CHANGE, Date.parse(CHANGE.respond_by)), false);
  assert.equal(canAnswer(CHANGE, null), false);
  assert.equal(canAnswer({ ...CHANGE, decision: 'ACCEPTED' }, NOW), false);
});

test('일행 대표 동의는 받은 수와 필요한 수로 보여 준다', () => {
  assert.equal(consentText(CHANGE.consent), '1/2 완료');
  assert.equal(consentText({ required_count: 2, waiting_count: 0 }), '2/2 완료');
  assert.equal(consentText({ required_count: 0, waiting_count: 0 }), '필요 없음');
});

test('변경안이 있으면 자주 확인하고 마감에도 확인한다', async () => {
  const { duty } = await setup();
  assert.deepEqual(watchOf(duty.get().current), { every: 3000, deadline: CHANGE.respond_by });
  assert.deepEqual(watchOf(null), { every: null, deadline: null });
});

test('수락만으로 끝내지 않고, 배정의 제안이 바뀐 뒤에만 확정으로 본다', async () => {
  const { server, store, duty, next } = await setup();
  server.onPost = async () => {
    next({ pickup_change: { ...CHANGE, decision: 'ACCEPTED' } });
    return { proposal_id: 'PC-1', decision: 'ACCEPTED', result: 'WAITING_CONSENT', trip_id: 'T-1' };
  };
  await Promise.all([store.reply('ACCEPTED', CHANGE), store.reply('ACCEPTED', CHANGE), store.reply('DECLINED', CHANGE)]);
  assert.deepEqual(server.sent, [{ path: '/driver/dispatch-proposals/PC-1/responses', body: { version: 1, attempt_no: 1, decision: 'ACCEPTED' }, key: 'key-1' }]);
  assert.deepEqual([store.get().end, store.get().shown?.decision, store.get().reply], [null, 'ACCEPTED', null]);
  next({ pickup_change: null, trip: { ...TRIP, proposal_id: 'PC-1', pickup: CHANGE.pickup } });
  await duty.load();
  assert.equal(store.get().end, 'CONFIRMED');
});

test('거절하면 사유를 보내고, 배정이 그대로인 것을 거절로 보여 준다', async () => {
  const { server, store, next } = await setup();
  server.onPost = async () => {
    next({ pickup_change: null });
    return { proposal_id: 'PC-1', decision: 'DECLINED', result: 'DECLINED', trip_id: 'T-1' };
  };
  await store.reply('DECLINED', CHANGE);
  assert.deepEqual(server.sent[0].body, { version: 1, attempt_no: 1, decision: 'DECLINED', decline_reason: 'UNAVAILABLE' });
  assert.equal(store.get().end, 'DECLINED');
  assert.equal(store.get().shown?.proposal_id, 'PC-1');
});

test('응답을 잃으면 다시 조회하고, 아직 열려 있으면 같은 키로 다시 보낸다', async () => {
  const { server, store, next } = await setup();
  let count = 0;
  server.onPost = async () => {
    if (++count === 1) throw lost();
    next({ pickup_change: null, trip: { ...TRIP, proposal_id: 'PC-1' } });
    return { proposal_id: 'PC-1', decision: 'ACCEPTED', result: 'CONFIRMED', trip_id: 'T-1' };
  };
  await store.reply('ACCEPTED', CHANGE);
  assert.equal(server.sent.length, 2);
  assert.deepEqual(server.sent[0], server.sent[1]);
  assert.equal(store.get().end, 'CONFIRMED');
});

test('응답을 잃었지만 저장됐으면 다시 보내지 않는다', async () => {
  const { server, store, next } = await setup();
  server.onPost = async () => {
    next({ pickup_change: { ...CHANGE, decision: 'ACCEPTED' } });
    throw lost();
  };
  await store.reply('ACCEPTED', CHANGE);
  assert.equal(server.sent.length, 1);
  assert.equal(store.get().shown?.decision, 'ACCEPTED');
});

test('답하기 전에 끝났으면 만료로, 배정이 없어졌으면 취소로 보여 준다', async () => {
  const late = await setup();
  late.server.now = DUE + 30_000;
  late.next({ pickup_change: null });
  await late.duty.load();
  await settle();
  assert.equal(late.store.get().end, 'CLOSED');
  const gone = await setup();
  gone.next({ duty_status: 'ONLINE', pickup_change: null, trip: null });
  await gone.duty.load();
  await settle();
  assert.equal(gone.store.get().end, 'CANCELED');
});

test('거부된 답은 이유를 남기고, 화면에 있던 변경안이 아니면 보내지 않는다', async () => {
  const { server, store, next } = await setup();
  await store.reply('ACCEPTED', { ...CHANGE, proposal_id: 'PC-0' });
  assert.equal(server.sent.length, 0);
  server.onPost = async () => {
    next({ pickup_change: null });
    throw new ApiError(410, 'PROPOSAL_EXPIRED', '응답 시간이 지났습니다.');
  };
  await store.reply('ACCEPTED', CHANGE);
  assert.deepEqual([server.sent.length, store.get().notice, store.get().end], [1, '응답 시간이 지났습니다.', 'CHECKING']);
});

test('새 변경안이 오면 앞의 결과와 알림을 거둔다', async () => {
  const { store, duty, next } = await setup();
  next({ pickup_change: null });
  await duty.load();
  next({ pickup_change: { ...CHANGE, proposal_id: 'PC-2' } });
  await duty.load();
  assert.deepEqual([store.get().shown?.proposal_id, store.get().end, store.get().notice], ['PC-2', null, '']);
});

test('승차장 변경 알림을 받으면 바로 다시 조회한다', async () => {
  const { duty, store, next } = await setup();
  next({ pickup_change: null, trip: { ...TRIP, proposal_id: 'PC-1' } });
  duty.onEvent({ event_id: 'e1', type: 'pickup.changed', occurred_at: '', scope: 'SHIFT', scope_id: 'S1', state_version: 6, data: { trip_id: 'T-1' } });
  await duty.settled();
  assert.equal(store.get().end, 'CONFIRMED');
});

test('끝난 결과도 다시 조회한 배정에 맞춘다', async () => {
  const late = await setup();
  late.server.now = DUE + 30_000;
  late.next({ pickup_change: null });
  await late.duty.load();
  await settle();
  assert.equal(late.store.get().end, 'CLOSED');
  late.next({ trip: { ...TRIP, proposal_id: 'PC-1' } });
  await late.duty.load();
  assert.equal(late.store.get().end, 'CONFIRMED');
  late.next({ duty_status: 'ONLINE', trip: null });
  await late.duty.load();
  assert.equal(late.store.get().end, 'CANCELED');

  const declined = await setup();
  declined.server.onPost = async () => void declined.next({ pickup_change: null });
  await declined.store.reply('DECLINED', CHANGE);
  await declined.duty.load();
  assert.equal(declined.store.get().end, 'DECLINED');
  declined.next({ duty_status: 'ONLINE', trip: null });
  await declined.duty.load();
  assert.equal(declined.store.get().end, 'CANCELED');
});

test('저장된 수락은 다시 조회하지 못해도 되돌리지 않는다', async () => {
  const { server, store, duty } = await setup();
  server.onPost = async () => ({});
  await store.reply('ACCEPTED', CHANGE);
  duty.set({ error: '인터넷 연결을 확인해 주세요.' });
  assert.equal(store.get().shown?.decision, 'ACCEPTED');
});

test('앞 변경안의 실패를 새 변경안에 보여 주지 않는다', async () => {
  const { server, store, next } = await setup();
  server.onPost = async () => {
    next({ pickup_change: { ...CHANGE, proposal_id: 'PC-2' } });
    throw new ApiError(410, 'PROPOSAL_EXPIRED', '응답 시간이 지났습니다.');
  };
  await store.reply('ACCEPTED', CHANGE);
  assert.deepEqual([store.get().shown?.proposal_id, store.get().notice], ['PC-2', '']);
});

test('마감 정각에는 답을 보내지 않고, 응답을 잃은 뒤 마감되면 다시 보내지 않는다', async () => {
  const late = await setup();
  late.server.now = Date.parse(CHANGE.respond_by);
  await late.store.reply('ACCEPTED', CHANGE);
  assert.equal(late.server.sent.length, 0);

  const { server, store } = await setup();
  server.onPost = async () => {
    server.now = Date.parse(CHANGE.respond_by);
    throw lost();
  };
  await store.reply('ACCEPTED', CHANGE);
  assert.deepEqual([server.sent.length, store.get().reply], [1, null]);
});

test('앞 변경안의 답이 끝나지 않아도 새 변경안에 바로 답할 수 있다', async () => {
  const { server, store, duty, next } = await setup();
  const ends: ((value: unknown) => void)[] = [];
  server.onPost = () => new Promise((done) => ends.push(done));
  const first = store.reply('ACCEPTED', CHANGE);
  const second = { ...CHANGE, proposal_id: 'PC-2' };
  next({ pickup_change: second });
  await duty.load();
  assert.equal(store.get().reply, null);
  const answer = store.reply('DECLINED', second);
  assert.equal(server.sent.length, 2);
  ends[0]({});
  await first;
  assert.deepEqual([store.get().reply?.decision, store.get().shown?.decision], ['DECLINED', null]);
  ends[1]({});
  await answer;
  assert.deepEqual([store.get().end, store.get().reply], ['DECLINED', null]);
});

test('승차장 이름의 끝소리에 맞춰 조사를 붙인다', () => {
  assert.deepEqual(['가 구역', '정문 앞', '1번 출구', '서울', 'Gate A', ''].map(withRo), ['가 구역으로', '정문 앞으로', '1번 출구로', '서울로', 'Gate A로', '로']);
});
