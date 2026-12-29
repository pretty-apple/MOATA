import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import { createDuty, type Me } from '../shift/duty.ts';
import { openTrip } from './entry.ts';
import { canReply, createOffer, currentOf } from './offer.ts';

const NOW = Date.parse('2026-12-24T13:04:30Z');
const SHIFT = { shift_id: 'S1', vehicle_id: 'V1', duty_status: 'ONLINE' as const, online_at: '2026-12-24T12:00:00Z' };
const ME = { driver_id: 'D1', account_status: 'ACTIVE', approval_status: 'APPROVED', vehicle: {}, shift: SHIFT } as unknown as Me;
const ASKED = { proposal_id: 'PR-5', version: 1, attempt_no: 1, respond_by: '2026-12-24T13:04:41Z', pickup: {}, dropoff_areas: [], can_respond: true };
const TRIP = { trip_id: 'T-1', proposal_id: 'PR-5', trip_status: 'ASSIGNED', parties: [], stops: [] };
const DONE = { trip_id: 'T-1', proposal_id: 'PR-5', decision: 'ACCEPTED', result: 'CONFIRMED' };
const IDLE = { shift_id: 'S1', server_time: '', state_version: 5, duty_status: 'ONLINE', pending_request: ASKED as object | null, trip: null as object | null };
const lost = () => new ApiError(0, 'NETWORK', '인터넷 연결을 확인해 주세요.');

function setup() {
  const server = {
    me: structuredClone(ME),
    current: structuredClone(IDLE),
    failRead: false,
    onPost: async (): Promise<unknown> => (server.assign(), DONE),
    assign(trip: object = {}, duty_status = 'ASSIGNED') {
      server.current = { ...server.current, duty_status, state_version: server.current.state_version + 1, pending_request: null, trip: { ...TRIP, ...trip } };
    },
  };
  const request = (async (method: string, path: string) => {
    if (method === 'POST') return server.onPost();
    if (server.failRead) throw lost();
    if (path.startsWith('/driver/trips/')) throw new ApiError(404, 'NOT_FOUND', '');
    return structuredClone(path === '/driver/auth/me' ? server.me : server.current);
  }) as never;
  const duty = createDuty(request);
  const offer = createOffer({ duty, request, now: () => NOW, newKey: () => 'key', wait: async () => {} });
  duty.open();
  const accept = async () => {
    await duty.load();
    await offer.reply('ACCEPTED');
  };
  return { server, duty, offer, accept };
}

test('확정을 확인한 수락은 같은 운행으로 한 번만 이동한다', async () => {
  for (const isEventFirst of [true, false]) {
    const { server, duty, offer, accept } = setup();
    const held: boolean[] = [];
    duty.subscribe(() => { if (duty.get().current?.trip && offer.get().reply) held.push(offer.isEntering('PR-5')); });
    server.onPost = async () => {
      server.assign();
      if (isEventFirst) await duty.load();
      return DONE;
    };
    await accept();
    assert.ok(held.every(Boolean), '확인하는 동안에는 홈으로 보내지 않는다');
    assert.ok(offer.isEntering('PR-5'));
    assert.equal(offer.takeEntry('PR-6'), null);
    assert.equal(offer.takeEntry('PR-5'), 'T-1');
    await duty.load();
    assert.equal(offer.takeEntry('PR-5'), null);
    assert.ok(offer.isEntering('PR-5'), '이동하는 동안 홈 이동이 끼어들지 않는다');
  }
});

test('응답이 끊기면 D5가 같은 제안일 때만 이동한다', async () => {
  for (const [proposal_id, expected] of [['PR-5', 'T-1'], ['PR-9', null], [undefined, null]] as const) {
    const { server, offer, accept } = setup();
    server.onPost = async () => {
      server.assign({ proposal_id });
      throw lost();
    };
    await accept();
    assert.equal(offer.takeEntry('PR-5'), expected);
  }
});

test('응답 필드가 빠지거나 D5와 어긋나면 이동하지 않는다', async () => {
  const cases: [object, object, string?][] = [
    [{ ...DONE, result: undefined }, {}],
    [{ ...DONE, decision: undefined }, {}],
    [{ ...DONE, trip_id: null }, {}],
    [{ ...DONE, trip_id: 'T-2' }, {}],
    [{ ...DONE, trip_id: '' }, { trip_id: '' }],
    [{ ...DONE, trip_id: 'demo' }, { trip_id: 'demo' }],
    [DONE, { proposal_id: 'PR-9' }],
    [DONE, { trip_status: 'COMPLETED' }],
    [DONE, { trip_status: 'IN_PROGRESS' }],
  ];
  for (const [reply, trip] of cases) {
    const { server, offer, accept } = setup();
    server.onPost = async () => (server.assign(trip), reply);
    await accept();
    assert.equal(offer.takeEntry('PR-5'), null, JSON.stringify([reply, trip]));
    assert.equal(offer.isEntering('PR-5'), false);
  }
});

test('거절·거부·조회 실패·근무나 기사 교체에는 이동하지 않는다', async () => {
  const rejected = setup();
  await rejected.duty.load();
  rejected.server.onPost = async () => (rejected.server.current = { ...rejected.server.current, state_version: 6, pending_request: null }, { decision: 'DECLINED' });
  await rejected.offer.reply('REJECTED', 'UNAVAILABLE');
  assert.equal(rejected.offer.takeEntry('PR-5'), null);

  for (const change of [
    (s: ReturnType<typeof setup>['server']) => { throw new ApiError(409, 'PROPOSAL_CLOSED', '끝난 요청이에요.'); },
    (s: ReturnType<typeof setup>['server']) => { s.assign(); s.failRead = true; },
    (s: ReturnType<typeof setup>['server']) => { s.assign(); s.me = { ...ME, driver_id: 'D2' }; },
    (s: ReturnType<typeof setup>['server']) => { s.assign(); s.me = { ...ME, shift: { ...SHIFT, shift_id: 'S2' } }; s.current = { ...s.current, shift_id: 'S2' }; },
  ]) {
    const { server, offer, accept } = setup();
    server.onPost = async () => (change(server), DONE);
    await accept();
    assert.equal(offer.takeEntry('PR-5'), null);
  }
});

test('이동 직전에 취소됐거나 로그인이 끝났으면 이동하지 않는다', async () => {
  const canceled = setup();
  await canceled.accept();
  canceled.server.current = { ...IDLE, state_version: 9, pending_request: null };
  await canceled.duty.load();
  assert.equal(canceled.offer.takeEntry('PR-5'), null);
  assert.equal(canceled.offer.isEntering('PR-5'), false);

  const closed = setup();
  await closed.accept();
  closed.duty.close();
  assert.equal(closed.offer.takeEntry('PR-5'), null);
});

test('홈에서는 다시 조회해 누른 운행이 그대로일 때만 연다', async () => {
  for (const [status, trip_status] of [['ASSIGNED', 'ASSIGNED'], ['ON_TRIP', 'IN_PROGRESS']]) {
    const { server, duty } = setup();
    server.assign({ trip_status }, status);
    await duty.load();
    let pushed = 0;
    await openTrip(duty, 'T-1', () => true, () => pushed++);
    await openTrip(duty, 'T-1', () => false, () => pushed++);
    assert.equal(pushed, 1);
  }
  for (const change of [
    (s: ReturnType<typeof setup>['server']) => s.assign({ trip_id: 'T-2' }),
    (s: ReturnType<typeof setup>['server']) => { s.current = { ...IDLE, state_version: 9, pending_request: null }; },
    (s: ReturnType<typeof setup>['server']) => { s.me = { ...ME, driver_id: 'D2' }; },
    (s: ReturnType<typeof setup>['server']) => { s.failRead = true; },
  ]) {
    const { server, duty } = setup();
    server.assign();
    await duty.load();
    change(server);
    await assert.rejects(openTrip(duty, 'T-1', () => true, () => assert.fail('열면 안 된다')), ApiError);
  }
});

test('D4의 제안 ID나 본문이 없거나 D5의 근무 ID가 빠지면 이동하지 않는다', async () => {
  for (const [reply, current] of [
    [{ ...DONE, proposal_id: undefined }, {}],
    [{ ...DONE, proposal_id: 'PR-9' }, {}],
    [null, {}],
    [undefined, {}],
    [DONE, { shift_id: undefined }],
  ] as const) {
    const { server, offer, accept } = setup();
    server.onPost = async () => {
      server.assign();
      server.current = { ...server.current, ...current };
      return reply;
    };
    await accept();
    assert.equal(offer.takeEntry('PR-5'), null, JSON.stringify([reply, current]));
  }
});

test('제안 ID가 없는 화면은 이동 중으로 보지 않는다', async () => {
  const { offer, duty } = setup();
  await duty.load();
  assert.equal(offer.isEntering(undefined as never), false);
});

test('화면에 보였던 요청이 바뀌면 옛 버튼은 보내지 않는다', async () => {
  const shown = { ...ASKED, driverId: 'D1', shiftId: 'S1' };
  for (const change of [{ proposal_id: 'PR-6' }, { version: 2 }, { attempt_no: 2 }, {}] as const) {
    for (const decision of ['ACCEPTED', 'REJECTED'] as const) {
      const { server, duty, offer } = setup();
      let sent = 0;
      server.onPost = async () => (sent++, server.assign(), DONE);
      await duty.load();
      server.current = { ...server.current, state_version: 6, pending_request: { ...ASKED, ...change } };
      await duty.load();
      await offer.reply(decision, 'UNAVAILABLE', shown);
      assert.equal(sent, Object.keys(change).length ? 0 : 1, JSON.stringify([change, decision]));
    }
  }
  for (const other of [{ driverId: 'D2' }, { shiftId: 'S2' }]) {
    const { server, duty, offer } = setup();
    server.onPost = async () => assert.fail('보내면 안 된다');
    await duty.load();
    await offer.reply('ACCEPTED', undefined, { ...shown, ...other });
  }
});

test('수락을 확인하는 사이나 이동 전에 새 회차를 보면 이동하지 않는다', async () => {
  for (const change of [{ attempt_no: 2 }, { version: 2 }, { proposal_id: 'PR-6' }]) {
    for (const isLost of [true, false]) {
      const { server, duty, offer, accept } = setup();
      server.onPost = async () => {
        server.current = { ...server.current, state_version: 6, pending_request: { ...ASKED, ...change } };
        await duty.load();
        server.assign();
        if (isLost) throw lost();
        return DONE;
      };
      await accept();
      assert.equal(offer.takeEntry('PR-5'), null, JSON.stringify([change, isLost]));
      assert.equal(offer.isEntering('PR-5'), false);
    }
  }
  const later = setup();
  await later.accept();
  later.server.current = { ...later.server.current, state_version: 9, pending_request: { ...ASKED, attempt_no: 2 } };
  await later.duty.load();
  later.server.current = { ...later.server.current, state_version: 10, pending_request: null };
  await later.duty.load();
  assert.equal(later.offer.takeEntry('PR-5'), null);
});

test('홈에서 재조회한 직후 취소·로그아웃·운행 교체가 끼어들면 열지 않는다', async () => {
  for (const interrupt of [
    (duty: ReturnType<typeof setup>['duty']) => duty.set({ current: null }),
    (duty: ReturnType<typeof setup>['duty']) => duty.close(),
    (duty: ReturnType<typeof setup>['duty']) => duty.set({ current: { ...duty.get().current!, trip: { ...TRIP, trip_id: 'T-2' } } }),
  ]) {
    for (let depth = 1; depth <= 8; depth++) {
      const { server, duty } = setup();
      server.assign();
      await duty.load();
      let isInterrupted = false;
      const later = (left: number) => queueMicrotask(() => left > 1 ? later(left - 1) : (interrupt(duty), isInterrupted = true));
      const stop = duty.subscribe(() => {
        stop();
        later(depth);
      });
      // 끼어든 뒤에 여는 일이 없어야 한다. 끼어들기 전에 연 것은 정상이다.
      await openTrip(duty, 'T-1', () => true, () => assert.equal(isInterrupted, false, `depth ${depth}`)).catch((e) => {
        if (!(e instanceof ApiError)) throw e;
      });
    }
  }
});

test('기사나 근무를 확인하지 못하면 처음에도 다시도 보내지 않고, 같으면 같은 명령을 다시 보낸다', async () => {
  for (const decision of ['ACCEPTED', 'REJECTED'] as const) {
    for (const [change, count] of [[{ driver_id: 'D2' }, 1], [{ driver_id: undefined }, 1], [{}, 2]] as const) {
      const { server, duty, offer } = setup();
      let sent = 0;
      server.onPost = async () => {
        if (++sent === 1) {
          server.me = { ...ME, ...change } as Me;
          throw lost();
        }
        server.assign();
        return DONE;
      };
      await duty.load();
      await offer.reply(decision, 'UNAVAILABLE');
      assert.equal(sent, count, JSON.stringify([decision, change]));
    }
    for (const missing of ['driver', 'shift'] as const) {
      const { server, duty, offer } = setup();
      server.onPost = async () => assert.fail('보내면 안 된다');
      server.me = (missing === 'driver' ? { ...ME, driver_id: undefined } : { ...ME, shift: { ...SHIFT, shift_id: undefined } }) as unknown as Me;
      if (missing === 'shift') server.current = { ...server.current, shift_id: undefined as never };
      await duty.load();
      assert.equal(canReply({ me: duty.get().me, current: currentOf(duty), reply: null }, NOW), false, missing);
      await offer.reply(decision, 'UNAVAILABLE', { ...ASKED, driverId: duty.get().me?.driver_id, shiftId: duty.get().me?.shift?.shift_id });
    }
  }
});

test('공백이나 숫자인 기사 ID로는 보내지도 이동하지도 않는다', async () => {
  for (const driver_id of ['   ', 123]) {
    for (const decision of ['ACCEPTED', 'REJECTED'] as const) {
      const { server, duty, offer } = setup();
      server.onPost = async () => assert.fail('보내면 안 된다');
      server.me = { ...ME, driver_id } as unknown as Me;
      await duty.load();
      assert.equal(canReply({ me: duty.get().me, current: currentOf(duty), reply: null }, NOW), false);
      await offer.reply(decision, 'UNAVAILABLE');
      assert.equal(offer.takeEntry('PR-5'), null);
    }
    const { server, duty } = setup();
    server.me = { ...ME, driver_id } as unknown as Me;
    server.assign();
    await duty.load();
    await assert.rejects(openTrip(duty, 'T-1', () => true, () => assert.fail('열면 안 된다')), ApiError);
  }
});
