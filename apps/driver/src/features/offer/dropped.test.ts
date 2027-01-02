import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import type { StreamEvent } from '../../../../packages/shared/src/sequence.ts';
import { sendCancel } from '../shift/controls.ts';
import { createDuty } from '../shift/duty.ts';
import { createChange, watchOf, type Change } from './change.ts';
import { createOffer, type PastTrip } from './offer.ts';

const NOW = Date.parse('2026-12-30T07:00:00Z');
const BY = '2026-12-30T07:00:45Z';
const DUE = Date.parse(BY);
const at = (seconds: number) => new Date(DUE + seconds * 1000).toISOString().replace('.000', '');
const place = (id: string, name: string, bay_name: string) => ({ pickup_zone_id: id, name, bay_id: `${id}-1`, bay_name, lat: 37.5, lng: 127 });
const CHANGE: Change = {
  proposal_id: 'PC-1', version: 1, attempt_no: 1, reason: 'ZONE_CLOSED', current: place('A', '가 구역', '2번 칸'), pickup: place('B', '나 구역', '3번 칸'),
  pickup_at: '2026-12-30T07:10:00Z', respond_by: BY, decision: null, consent: { required_count: 0, waiting_count: 0 },
};
const TRIP = { trip_id: 'T-1', proposal_id: 'PR-5', trip_status: 'ASSIGNED', stops: [], parties: [], pickup: CHANGE.current };
const SAVED = { proposal_id: 'PC-1', decision: 'DECLINED', result: 'DECLINED', trip_id: 'T-1' };
const lost = () => new ApiError(0, 'NETWORK', '인터넷 연결을 확인해 주세요.');
const canceled = (canceled_at: string | null, cancel_reason = 'DRIVER_CANCELED'): PastTrip => ({ trip_id: 'T-1', status: 'CANCELED', cancel_reason, canceled_at });
const tick = () => new Promise<void>((resolve) => setTimeout(resolve, 0));
const GENERIC = '배정이 취소됐어요.';
const NOTICES = { DROPPED_DECLINED: '승차장 변경을 거절해 배차에서 빠졌어요', DROPPED_SILENT: '승차장 변경에 답하지 않아 배차에서 빠졌어요', CANCELED: GENERIC };

async function setup(change = CHANGE) {
  const server = {
    shift: 'S1' as string | null, status: 'ASSIGNED', version: 5, trip: TRIP as object | null, change: change as Change | null, asked: null as object | null,
    now: NOW as number | null, past: null as PastTrip | null, sent: 0, reads: 0, pastReads: 0,
    onPost: (async () => SAVED) as () => Promise<unknown>,
    onGet: (async () => {}) as (path: string) => Promise<void>,
  };
  const request = (async (method: string, path: string) => {
    if (method === 'POST') return server.sent++, server.onPost();
    const isPast = path.startsWith('/driver/trips/');
    if (isPast) server.pastReads++;
    if (path === '/driver/dispatch/current') server.reads++;
    const answer = structuredClone(
      path === '/driver/auth/me' ? { driver_id: 'D1', shift: server.shift && { shift_id: server.shift, duty_status: server.status } }
        : isPast ? server.past
          : { shift_id: server.shift, server_time: '', duty_status: server.status, state_version: server.shift ? server.version : null, pending_request: server.asked, trip: server.trip, pickup_change: server.change });
    await server.onGet(path);
    if (isPast && !answer) throw new ApiError(404, 'NOT_FOUND', '');
    return answer;
  }) as never;
  const duty = createDuty(request);
  const links = { duty, request, now: () => server.now, newKey: () => 'key', wait: async () => {} };
  const store = createChange(links);
  const offer = createOffer({ ...links, judge: store.judge });
  duty.open();
  await duty.load();
  const rest = async () => {
    for (let i = 0; i < 8; i++) {
      await tick();
      await duty.settled();
    }
  };
  const drop = (canceled_at: string | null, status = 'ONLINE', cancel_reason?: string) => {
    Object.assign(server, { trip: null, change: null, status, version: server.version + 2, past: canceled(canceled_at, cancel_reason) });
    if (status === 'OFFLINE') server.shift = null;
  };
  const expire = () => void (server.change = null);
  let events = 0;
  const hear = (type: string, data: object, over: Partial<StreamEvent> = {}) => {
    const event = { event_id: `e${++events}`, type, occurred_at: '2026-12-30T07:00:46Z', scope: 'SHIFT', scope_id: 'S1', state_version: type === 'dispatch.canceled' || server.trip ? server.version : server.version - 1, data, ...over };
    store.judge.onEvent(event);
    offer.onEvent(event);
    duty.onEvent(event);
  };
  const close = (close_reason: string, over: object = {}, event: Partial<StreamEvent> = {}) =>
    hear('pickup.change_proposed', { trip_id: 'T-1', proposal_id: 'PC-1', version: 1, status: 'CLOSED', close_reason, ...over }, event);
  const poll = async () => {
    store.poll();
    await rest();
  };
  const view = () => ({ end: store.get().end, notice: offer.get().notice });
  const expectEnd = (end: keyof typeof NOTICES | 'CHECKING' | 'DECLINED' | 'CLOSED', notice = (NOTICES as Record<string, string>)[end] ?? '') =>
    assert.deepEqual(view(), { end, notice });
  return { server, duty, store, offer, rest, drop, expire, hear, close, poll, view, expectEnd };
}
const isWatching = ({ duty, store }: Awaited<ReturnType<typeof setup>>) => watchOf(duty.get().current, store.get().end).every === 3000;

test('거절이 저장되고 배정이 끝났으면 거절로 빠진 것이다', async () => {
  const s = await setup();
  s.server.onPost = async () => (s.drop(at(-20)), SAVED);
  await s.store.reply('DECLINED', CHANGE);
  await s.rest();
  s.expectEnd('DROPPED_DECLINED');
  assert.equal(isWatching(s), false);
});

test('거절이 저장됐지만 배정이 남았으면 배정은 그대로이고, 나중에 직접 취소해도 빠졌다고 하지 않는다', async () => {
  const s = await setup();
  s.server.onPost = async () => (s.expire(), SAVED);
  await s.store.reply('DECLINED', CHANGE);
  await s.rest();
  s.expectEnd('DECLINED');
  assert.equal(isWatching(s), false);
  s.drop(at(60));
  s.close('NO_DRIVER');
  s.hear('dispatch.canceled', { trip_id: 'T-1' });
  await s.rest();
  assert.equal(s.view().end, 'CANCELED');
  assert.match(s.view().notice, /배정이 취소됐어요\. 기사님이 취소했어요\.$/);
});

test('거절이 저장된 뒤 조회에 실패하면 확인하는 중이고, 나중에 성공하면 정한다', async () => {
  for (const isKept of [true, false]) {
    const s = await setup();
    s.server.onPost = async () => {
      if (isKept) s.expire();
      else s.drop(at(-20));
      s.server.onGet = async () => { throw lost(); };
      return SAVED;
    };
    await s.store.reply('DECLINED', CHANGE);
    await s.poll();
    assert.equal(s.view().end, 'CHECKING');
    assert.equal(isWatching(s), true);
    s.server.onGet = async () => {};
    await s.poll();
    s.expectEnd(isKept ? 'DECLINED' : 'DROPPED_DECLINED');
    assert.equal(isWatching(s), false);
  }
});

test('거절의 응답을 잃으면 마감보다 먼저 끝난 것만 거절로 본다', async () => {
  for (const heard of [true, false])
    for (const [seconds, end] of [[-1, 'DROPPED_DECLINED'], [0, 'CANCELED'], [1, 'CANCELED']] as const) {
      const s = await setup();
      s.server.onPost = async () => {
        s.drop(at(seconds));
        if (heard) s.close('NO_DRIVER');
        throw lost();
      };
      await s.store.reply('DECLINED', CHANGE);
      await s.rest();
      s.expectEnd(end);
      assert.equal(s.server.sent, 1);
    }
});

test('거절이 늦어 거부됐으면 답하지 않은 것이다. 먼저 보낸 답의 결과를 몰랐어도 같다', async () => {
  for (const code of ['PROPOSAL_EXPIRED', 'PROPOSAL_ALREADY_CLOSED'])
    for (const isLostFirst of [false, true]) {
      const s = await setup();
      s.server.onPost = async () => {
        if (isLostFirst && s.server.sent === 1) throw lost();
        s.drop(at(1));
        throw new ApiError(409, code, '늦었어요.');
      };
      await s.store.reply('DECLINED', CHANGE);
      await s.rest();
      s.expectEnd('DROPPED_SILENT');
    }
});

test('결과를 모르는 답 뒤의 일시적인 거부로는 저장되지 않았다고 단정하지 않는다', async () => {
  const s = await setup();
  s.server.onPost = async () => {
    if (s.server.sent === 1) throw lost();
    s.drop(at(1));
    throw new ApiError(429, 'TOO_MANY_REQUESTS', '잠시 후 다시 시도해 주세요.');
  };
  await s.store.reply('DECLINED', CHANGE);
  await s.rest();
  s.expectEnd('CANCELED');
});

test('답하지 않고 마감되면 운행이 잠시 남아도 계속 확인하고, 없어지면 무응답으로 정한 뒤 멈춘다', async () => {
  const s = await setup();
  s.server.now = DUE;
  s.expire();
  await s.duty.refresh();
  await s.rest();
  for (let i = 0; i < 3; i++) {
    s.expectEnd('CHECKING');
    assert.equal(isWatching(s), true);
    await s.poll();
  }
  s.drop(at(1));
  s.close('NO_DRIVER');
  s.hear('dispatch.canceled', { trip_id: 'T-1' });
  assert.equal(s.view().notice, GENERIC);
  await s.rest();
  s.expectEnd('DROPPED_SILENT');
  assert.equal(isWatching(s), false);
});

test('무응답인데 이벤트를 놓치면 마감 뒤에 끝난 것만 무응답으로 본다', async () => {
  for (const [seconds, end] of [[-1, 'CANCELED'], [0, 'DROPPED_SILENT'], [1, 'DROPPED_SILENT']] as const) {
    const s = await setup();
    s.server.now = DUE + 2000;
    s.drop(at(seconds));
    await s.poll();
    s.expectEnd(end);
  }
});

test('REP_TIMEOUT으로 닫히면 배정이 남고, NO_DRIVER 뒤의 조회에 운행이 남아도 30초를 기다리지 않는다', async () => {
  for (const reason of ['REP_TIMEOUT', 'NO_DRIVER']) {
    const s = await setup();
    s.server.now = DUE + 1000;
    s.expire();
    s.server.version++;
    s.close(reason);
    await s.rest();
    s.expectEnd('CLOSED');
    assert.equal(isWatching(s), false);
  }
});

test('이벤트가 없으면 마감 30초 뒤에 새로 시작한 조회에도 운행이 남아야 끝낸다', async () => {
  const s = await setup();
  s.expire();
  s.server.now = DUE + 29_999;
  await s.poll();
  s.expectEnd('CHECKING');
  s.server.now = null;
  await s.poll();
  s.expectEnd('CHECKING');
  s.server.now = DUE + 30_000;
  await s.poll();
  s.expectEnd('CLOSED');
  assert.equal(isWatching(s), false);
});

test('마감 30초 전에 시작한 조회가 30초 뒤에 끝나도 그 결과로 끝내지 않는다', async () => {
  const s = await setup();
  s.expire();
  s.server.now = DUE + 29_000;
  await s.duty.refresh();
  s.server.onGet = async () => void (s.server.now = DUE + 31_000);
  s.store.poll();
  await s.rest();
  s.expectEnd('CHECKING');
  await s.poll();
  s.expectEnd('CLOSED');
});

test('수락의 응답을 잃었는데 NO_DRIVER로 닫히면 무응답이고, 이벤트가 없으면 일반 취소다', async () => {
  for (const heard of [true, false]) {
    const s = await setup();
    s.server.onPost = async () => {
      s.server.now = DUE + 1000;
      s.drop(at(1));
      if (heard) s.close('NO_DRIVER');
      throw lost();
    };
    await s.store.reply('ACCEPTED', CHANGE);
    await s.rest();
    s.expectEnd(heard ? 'DROPPED_SILENT' : 'CANCELED');
  }
});

test('수락한 뒤 취소되면 빠졌다고 하지 않는다. 다른 기기에서 저장한 수락도 같다', async () => {
  const s = await setup();
  s.server.onPost = async () => ((s.server.change = { ...CHANGE, decision: 'ACCEPTED' }), { ...SAVED, decision: 'ACCEPTED' });
  await s.store.reply('ACCEPTED', CHANGE);
  const other = await setup({ ...CHANGE, decision: 'ACCEPTED' });
  for (const one of [s, other]) {
    one.drop(at(2));
    await one.poll();
    one.expectEnd('CANCELED');
  }
});

test('이 앱에서 직접 취소했으면 마감 앞뒤와 상관없이 직접 취소로 알린다', async () => {
  for (const seconds of [-10, 10])
    for (const isLost of [false, true]) {
      const s = await setup();
      await sendCancel(s.duty, 'T-1', async () => {
        s.drop(at(seconds));
        if (isLost) throw lost();
      }).catch(() => {});
      s.hear('dispatch.canceled', { trip_id: 'T-1' });
      await s.rest();
      assert.equal(s.view().end, 'CANCELED');
      assert.match(s.view().notice, /기사님이 취소했어요\.$/);
    }
});

test('서버가 확실히 거부한 직접 취소는 잊고, 결과를 몰랐던 취소는 나중에 거부돼도 잊지 않는다', async () => {
  const refuse = async () => { throw new ApiError(409, 'STALE_VERSION', ''); };
  for (const isLostFirst of [false, true]) {
    const s = await setup();
    if (isLostFirst) await sendCancel(s.duty, 'T-1', async () => { throw lost(); }).catch(() => {});
    await assert.rejects(sendCancel(s.duty, 'T-1', refuse));
    s.drop(at(1));
    s.close('NO_DRIVER');
    await s.rest();
    assert.equal(s.view().end, isLostFirst ? 'CANCELED' : 'DROPPED_SILENT');
  }
});

test('승객이 취소했거나 지난 운행을 읽지 못했으면 빠졌다고 하지 않는다', async () => {
  const s = await setup();
  s.drop(at(1), 'ONLINE', 'ALL_PARTIES_CANCELED');
  await s.poll();
  assert.equal(s.view().end, 'CANCELED');
  assert.match(s.view().notice, /승객이 모두 취소했어요\.$/);

  const unread = await setup();
  unread.drop(at(1));
  unread.server.past = null;
  unread.close('NO_DRIVER');
  await unread.rest();
  unread.expectEnd('CANCELED');
  assert.equal(isWatching(unread), false);
});

test('다른 이유로 닫힌 뒤 배정이 끝났으면 이 변경안 때문이 아니다', async () => {
  const s = await setup();
  s.drop(at(1));
  s.close('REP_TIMEOUT');
  await s.rest();
  assert.equal(s.view().end, 'CANCELED');
  assert.match(s.view().notice, /기사님이 취소했어요\.$/);
});

test('조회 도중 운행이 사라져 보여도 그 조회가 실패하면 정하지 않는다', async () => {
  const s = await setup();
  s.server.now = DUE + 1000;
  const { shift } = s.server;
  Object.assign(s.server, { trip: null, change: null, status: 'OFFLINE', shift, past: canceled(at(1)) });
  await s.duty.refresh();
  await s.rest();
  assert.equal(s.duty.get().current?.trip, null);
  s.expectEnd('CHECKING', GENERIC);
  assert.equal(s.server.pastReads, 0);
  assert.equal(isWatching(s), true);
  s.server.shift = null;
  await s.poll();
  s.expectEnd('DROPPED_SILENT');
});

test('이벤트 전에 시작한 조회가 이벤트 뒤에 끝나면 그 결과로 정하지 않는다', async () => {
  const s = await setup();
  s.server.now = DUE;
  s.expire();
  await s.duty.refresh();
  await s.rest();
  s.expectEnd('CHECKING');
  s.server.now = DUE + 31_000;
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  let count = 0;
  s.server.onGet = async (path) => {
    if (path === '/driver/dispatch/current' && ++count === 1) await gate;
  };
  s.store.poll();
  await tick();
  s.drop(at(1));
  s.store.judge.onEvent({ event_id: 'x', type: 'pickup.change_proposed', occurred_at: BY, scope: 'SHIFT', scope_id: 'S1', state_version: 7, data: { trip_id: 'T-1', proposal_id: 'PC-1', version: 1, status: 'CLOSED', close_reason: 'NO_DRIVER' } });
  release();
  await s.rest();
  s.expectEnd('DROPPED_SILENT');
});

test('영업이 끝난 뒤 늦게 온 닫힘 이벤트도 이유로 쓰고, 다른 변경안의 이벤트는 쓰지 않는다', async () => {
  const s = await setup();
  s.server.onPost = async () => (s.drop(at(1), 'OFFLINE'), Promise.reject(lost()));
  await s.store.reply('ACCEPTED', CHANGE);
  await s.rest();
  s.expectEnd('CANCELED');
  for (const [data, event] of [[{ proposal_id: 'PC-0' }, {}], [{ version: 2 }, {}], [{ trip_id: 'T-0' }, {}], [{ status: 'HELD' }, {}], [{}, { scope_id: 'S9' }], [{}, { scope: 'CALL' }]] as const)
    s.close('NO_DRIVER', data, event);
  await s.rest();
  s.expectEnd('CANCELED');
  s.close('NO_DRIVER', {}, { state_version: 1 });
  await s.rest();
  s.expectEnd('DROPPED_SILENT');
  assert.equal(s.duty.get().current?.duty_status, 'OFFLINE');
});

test('판단하는 중에 새 근무가 시작되면 이전 판단을 버린다', async () => {
  const s = await setup();
  s.expire();
  await s.duty.refresh();
  s.drop(at(1));
  Object.assign(s.server, { shift: 'S2', version: 1 });
  await s.duty.load();
  await s.rest();
  s.close('NO_DRIVER');
  await s.rest();
  assert.equal(s.view().end, 'CANCELED');
  assert.notEqual(s.view().notice, NOTICES.DROPPED_SILENT);
  assert.equal(isWatching(s), false);
});

test('로그아웃하면 판단을 멈추고, 새 로그인은 이전 판단과 직접 취소를 모른다', async () => {
  const s = await setup();
  await sendCancel(s.duty, 'T-1', async () => { throw lost(); }).catch(() => {});
  s.server.onPost = async () => (s.drop(at(-1)), s.duty.close(), SAVED);
  await s.store.reply('DECLINED', CHANGE);
  await s.rest();
  assert.equal(s.view().end, null);
  const reads = s.server.reads;
  await s.rest();
  assert.equal(s.server.reads, reads);
  const next = await setup();
  assert.equal(next.view().end, null);
  next.drop(at(1));
  next.close('NO_DRIVER');
  await next.rest();
  next.expectEnd('DROPPED_SILENT');
});

test('취소 이벤트 뒤 조회에 실패하면 옛 안내만 멈추고, 이유는 조회가 성공한 뒤에 알린다', async () => {
  const s = await setup();
  s.server.now = DUE + 1000;
  s.drop(at(1));
  s.server.onGet = async () => { throw lost(); };
  s.close('NO_DRIVER');
  s.hear('dispatch.canceled', { trip_id: 'T-1' });
  assert.equal(s.duty.get().current, null);
  await s.poll();
  s.expectEnd('CHECKING', GENERIC);
  assert.equal(isWatching(s), true);
  s.server.onGet = async () => {};
  await s.poll();
  s.expectEnd('DROPPED_SILENT');
});

test('지난 운행을 읽는 동안 새 배차가 왔다가 취소되면 앞 운행의 결과를 쓰지 않는다', async () => {
  const s = await setup();
  s.drop(at(1));
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  s.server.onGet = async (path) => {
    if (path === '/driver/trips/T-1') await gate;
  };
  s.close('NO_DRIVER');
  await s.rest();
  s.expectEnd('CHECKING', GENERIC);
  Object.assign(s.server, { trip: { ...TRIP, trip_id: 'T-2', proposal_id: 'PR-6' }, status: 'ASSIGNED', version: 9 });
  await s.duty.load();
  Object.assign(s.server, { trip: null, status: 'ONLINE', version: 11, past: { trip_id: 'T-2', status: 'CANCELED', cancel_reason: 'ALL_PARTIES_CANCELED', canceled_at: null } });
  await s.duty.load();
  await s.rest();
  release();
  await s.rest();
  assert.deepEqual(s.view(), { end: 'CANCELED', notice: '배정이 취소됐어요. 승객이 모두 취소했어요.' });
});

test('빠진 화면을 보는 중에 새 배차 요청이 와도 결과는 남고, 홈 알림은 지운다', async () => {
  const s = await setup();
  s.drop(at(1));
  s.close('NO_DRIVER');
  await s.rest();
  s.server.asked = { proposal_id: 'PR-9', version: 1, attempt_no: 1, respond_by: at(90) };
  s.server.version++;
  await s.duty.load();
  await s.rest();
  s.expectEnd('DROPPED_SILENT', '');
  s.close('NO_DRIVER');
  await s.rest();
  s.expectEnd('DROPPED_SILENT', '');
});

test('답할 수 있는 동안의 확인은 진행 중인 다른 조회를 밀어내지 않는다', async () => {
  const s = await setup();
  const mine = s.duty.sync();
  s.store.poll();
  await mine;
  assert.equal(s.view().end, null);
});
