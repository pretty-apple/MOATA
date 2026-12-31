import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import { boardedCount, boardingTitle, canLeaveWait, canReport, confirmedMe, createRide, fareTripOf, ridingTitle, seatOf, stopTime, waitText, watchOf } from './ride.ts';
import { createShare, createShelf } from './share.ts';

const CALL = 'C-1';
const AT = '2026-12-29T13:00:00Z';
const ME = 'P-1';
type Answer = any;

function setup() {
  const person = (participant_id: string, status = 'BOARDED') => ({ participant_id, display_name: '김윤서', seat: null, status, arrived_at: AT, boarded_at: status === 'BOARDED' ? AT : null });
  const server = {
    current: {
      call: { call_id: CALL, status: 'BOARDED', state_version: 5 }, trip: { trip_id: 'T-1', status: 'IN_PROGRESS' }, my_ride: { participant_id: ME, status: 'BOARDED' },
    } as Answer,
    boarding: { call_id: CALL, trip_id: 'T-1', is_pin_checked: true, passengers: [person(ME), person('P-2'), person('P-3')] } as Answer,
    info: { vehicle: { plate_number: '서울 32바 4829', model: '쏘나타', taxi_type: 'MEDIUM', color: '파란색' } } as Answer,
    assignment: { call_id: CALL, trip_id: 'T-1', stops: [{ sequence: 2, name: '강남역', eta: AT }], pickup: { name: 'B구역', bay_name: '3번 칸', entrance_name: '동문' }, party_pin: '4829' } as Answer,
    dispatch: { call_id: CALL, call_status: 'BOARDED', dispatch_status: 'ASSIGNED', trip: { trip_id: 'T-1', status: 'IN_PROGRESS' } } as Answer,
    trip: { trip_id: 'T-1', trip_status: 'IN_PROGRESS', boarded_at: AT, alighted_at: null, share_id: null } as Answer,
    receipt: { status: 'UNPAID', is_billing_held: false, payments: [] } as Answer,
    asked: [] as string[],
    onGet: (async () => {}) as (path: string) => Promise<void>,
  };
  const store = createRide({
    callId: CALL,
    request: (async (_: string, path: string) => {
      server.asked.push(path);
      const key = path === '/customer/calls/current' ? 'current' : path.endsWith('/receipt') ? 'receipt' : path.startsWith('/customer/trips/') ? 'trip' : path.endsWith('/boarding') ? 'boarding'
        : path.endsWith('/boarding-info') ? 'info' : path.endsWith('/assignment') ? 'assignment' : 'dispatch';
      const answer = structuredClone(server[key]);
      await server.onGet(path);
      return answer;
    }) as never,
  });
  store.open();
  const view = () => store.get().view as Answer;
  const count = (path: string) => server.asked.filter((one) => one === path).length;
  const end = (trip: object, call_status = 'COMPLETED') => {
    server.current = null;
    server.dispatch = { ...server.dispatch, call_status, dispatch_status: 'ENDED', trip: null };
    server.trip = { ...server.trip, ...trip };
  };
  return { server, store, view, count, end, person };
}

test('출발했고 내가 탔으면 운행 중 화면이다', async () => {
  const { store, view } = setup();
  await store.load();
  assert.equal(view().stage, 'RIDING');
  assert.deepEqual([view().ride.vehicle.plate_number, view().ride.stops.length, view().ride.me], ['서울 32바 4829', 1, { call_id: CALL, trip_id: 'T-1', participant_id: ME }]);
});

test('일행만 타고 나는 타지 않았으면 운행 중 화면이 나오지 않는다', async () => {
  const { server, store, view, person } = setup();
  server.current.my_ride.status = 'WAITING';
  server.boarding.passengers[0] = person(ME, 'WAITING');
  server.current.trip.status = 'ASSIGNED';
  await store.load();
  assert.equal(view().stage, 'BOARDING');
  assert.equal(boardingTitle(view().ride), '아직 타지 않았어요');
  server.current.trip.status = 'IN_PROGRESS';
  await store.load();
  assert.equal(view().stage, 'CHECKING');
});

test('일행 중 아무도 타지 않았으면 승차 안내로 돌아간다', async () => {
  const { server, store, view } = setup();
  server.current.trip.status = 'ASSIGNED';
  server.current.call.status = 'CONFIRMED';
  await store.load();
  assert.equal(view().stage, 'PICKUP');
});

test('운행이 비어 있고 다시 배차 중이면 끝났다고 하지 않고 호출 화면으로 보낸다', async () => {
  for (const dispatch_status of ['SEARCHING', 'WAITING_REPRESENTATIVES', 'WAITING_DRIVER', 'CONFIRMING']) {
    for (const part of ['trip', 'my_ride']) {
      const { server, store, view } = setup();
      server.current[part] = null;
      server.dispatch.dispatch_status = dispatch_status;
      await store.load();
      assert.equal(view().stage, 'CALL', `${dispatch_status} ${part}`);
    }
  }
});

test('운행이 비어 있는데 배정된 상태면 머물며 다시 확인한다', async () => {
  const { server, store, view } = setup();
  await store.load();
  server.current.trip = null;
  server.trip.trip_status = 'COMPLETED';
  await store.load();
  assert.equal(view().stage, 'CHECKING');
  assert.notEqual(store.get().error, '');
  assert.equal(watchOf(view()).every, 15_000);
  server.current.trip = { trip_id: 'T-1', status: 'IN_PROGRESS' };
  await store.load();
  assert.equal(view().stage, 'RIDING');
});

test('현재 호출이 없거나 다른 호출이어도 종료, 중단, 취소를 구분한다', async () => {
  for (const other of [null, 'C-9']) {
    for (const status of ['COMPLETED', 'INTERRUPTED', 'CANCELED']) {
      const { server, store, view, end } = setup();
      await store.load();
      end({ trip_status: status, alighted_at: AT });
      if (other) server.current = { call: { call_id: other, status: 'BOARDED', state_version: 1 }, trip: { trip_id: 'T-9', status: 'IN_PROGRESS' }, my_ride: { participant_id: 'P-9', status: 'BOARDED' } };
      await store.load();
      assert.deepEqual([view().stage, view().over, view().tripId], ['OVER', status, 'T-1'], `${other} ${status}`);
    }
  }
});

test('앱을 새로 열어 운행 ID를 몰라도 배차 요약의 운행으로 확인한다', async () => {
  const { server, store, view, end } = setup();
  end({ trip_status: 'COMPLETED', alighted_at: AT });
  server.dispatch.trip = { trip_id: 'T-1', status: 'COMPLETED' };
  await store.load();
  assert.deepEqual([view().over, view().tripId], ['COMPLETED', 'T-1']);
});

test('운행 없이 끝난 호출은 취소만 알리고 나머지는 호출 화면으로 보낸다', async () => {
  for (const [status, stage] of [['CANCELED', 'OVER'], ['UNMATCHED', 'CALL']]) {
    const { store, view, end } = setup();
    end({}, status);
    await store.load();
    assert.equal(view().stage, stage);
  }
});

test('타지 않고 끝난 사람에게 이용을 마쳤다고 하지 않는다', async () => {
  for (const [call, trip] of [['NO_SHOW', 'ASSIGNED'], ['NO_SHOW', 'CANCELED'], ['NO_SHOW', 'IN_PROGRESS'], ['COMPLETED', 'COMPLETED'], ['COMPLETED', 'INTERRUPTED']]) {
    const { store, view, end } = setup();
    await store.load();
    end({ trip_status: trip, boarded_at: null }, call);
    await store.load();
    assert.equal(view().over, 'NO_SHOW', `${call} ${trip}`);
  }
});

test('운행은 이어지는데 내 하차 시각이 있으면 나만 내린 것이다', async () => {
  const { store, view, end } = setup();
  await store.load();
  end({ alighted_at: AT });
  await store.load();
  assert.equal(view().over, 'ALIGHTED');
});

test('답이 어긋나거나 확인에 실패하면 끝났다고 하지 않는다', async () => {
  const one = setup();
  await one.store.load();
  one.end({});
  await one.store.load();
  assert.equal(one.view().stage, 'CHECKING');

  for (const path of ['/dispatch', '/customer/trips/T-1']) {
    const { server, store, view, end } = setup();
    await store.load();
    end({ trip_status: 'COMPLETED', alighted_at: AT });
    server.onGet = async (asked) => {
      if (asked.endsWith(path)) throw new ApiError(0, 'NETWORK', '끊김');
    };
    await store.load();
    assert.deepEqual([view().stage, store.get().error], ['CHECKING', '끊김']);
  }
});

test('읽는 동안 운행이나 버전이 바뀌면 버리고 처음부터 다시 읽는다', async () => {
  for (const change of [(c: Answer) => void (c.trip.trip_id = 'T-2'), (c: Answer) => void c.call.state_version++]) {
    const { server, store, view, count } = setup();
    server.onGet = async (path) => {
      if (!path.endsWith('/boarding-info')) return;
      server.onGet = async () => {};
      change(server.current);
      server.boarding.trip_id = server.assignment.trip_id = server.current.trip.trip_id;
      server.info.vehicle.plate_number = '서울 11가 1111';
    };
    await store.load();
    assert.deepEqual([view().stage, view().ride.vehicle.plate_number, count('/customer/calls/current')], ['RIDING', '서울 11가 1111', 4]);
  }
});

test('계속 바뀌면 바로 다시 읽기는 두 번까지만 한다', async () => {
  const { server, store, view, count } = setup();
  server.onGet = async (path) => {
    if (path.endsWith('/boarding-info')) server.current.call.state_version++;
  };
  await store.load();
  assert.deepEqual([view().stage, count(`/customer/calls/${CALL}/boarding-info`)], ['CHECKING', 3]);
});

test('탑승 상태나 배정이 다른 운행의 것이면 쓰지 않는다', async () => {
  for (const part of ['boarding', 'assignment'] as const) {
    const { server, store, view } = setup();
    server[part].trip_id = 'T-0';
    await store.load();
    assert.equal(view().stage, 'CHECKING', part);
  }
});

test('운행이 바뀐 것을 안 순간 이전 차량과 승객을 지운다', async () => {
  const { server, store, view } = setup();
  await store.load();
  server.current.trip.trip_id = 'T-2';
  let seen = '';
  server.onGet = async (path) => {
    if (path.endsWith('/boarding-info') && !seen) seen = view().stage;
  };
  await store.load();
  assert.equal(seen, 'CHECKING');
});

test('늦게 온 옛 답이 새 상태를 덮지 않는다', async () => {
  const { server, store, view } = setup();
  let release = () => {};
  server.onGet = () => new Promise<void>((resolve) => (release = resolve));
  const old = store.load();
  server.onGet = async () => {};
  server.current.my_ride.status = 'ALIGHTED';
  await store.load();
  release();
  await old;
  assert.equal(view().over, 'ALIGHTED');
});

test('나만 내리고 일행이 남아도 하차지와 승객을 바로 가린다', async () => {
  const { server, store, view } = setup();
  await store.load();
  server.current.my_ride.status = 'ALIGHTED';
  let seen: Answer;
  server.onGet = async (path) => {
    if (path.startsWith('/customer/trips/')) seen = structuredClone(view());
  };
  await store.load();
  for (const one of [seen, view()]) assert.deepEqual(one, { stage: 'OVER', over: 'ALIGHTED', tripId: 'T-1', shareId: null, isPartyRiding: true });
});

test('내린 뒤에는 확인에 실패해도 안내가 사라지지 않고, 나중에 중단돼도 내린 것이다', async () => {
  const { server, store, view, end } = setup();
  server.current.my_ride.status = 'ALIGHTED';
  await store.load();
  server.onGet = async () => {
    throw new ApiError(0, 'NETWORK', '끊김');
  };
  await store.load();
  assert.equal(view().over, 'ALIGHTED');
  server.onGet = async () => {};
  end({ trip_status: 'INTERRUPTED', alighted_at: AT });
  await store.load();
  assert.equal(view().over, 'ALIGHTED');
});

test('내린 뒤 요금이 정해지면 그때 요금 화면을 연다', async () => {
  const { server, store, view, end } = setup();
  server.current.my_ride.status = 'ALIGHTED';
  await store.load();
  assert.deepEqual([fareTripOf(view()), watchOf(view()).every], [null, 15_000]);
  end({ trip_status: 'COMPLETED', alighted_at: AT });
  await store.load();
  assert.deepEqual([fareTripOf(view()), watchOf(view()).every], [null, 15_000]);
  server.trip.share_id = 'S-1';
  await store.load();
  assert.deepEqual([fareTripOf(view()), watchOf(view()).every], ['T-1', null]);
});

test('현장 결제나 0원처럼 이미 낸 것으로 정해져도 요금 화면을 연다', async () => {
  const { server, store, view, end } = setup();
  await store.load();
  server.receipt.status = 'PAID';
  end({ trip_status: 'COMPLETED', alighted_at: AT, share_id: 'S-1' });
  await store.load();
  assert.equal(fareTripOf(view()), 'T-1');
});

test('청구가 보류되면 열지 않고, 보류가 풀리면 연다', async () => {
  const { server, store, view, end } = setup();
  await store.load();
  server.receipt.is_billing_held = true;
  end({ trip_status: 'COMPLETED', alighted_at: AT, share_id: 'S-1' });
  await store.load();
  assert.deepEqual([fareTripOf(view()), view().fare, watchOf(view()).every], [null, 'HELD', 15_000]);
  server.receipt.is_billing_held = false;
  await store.load();
  assert.equal(fareTripOf(view()), 'T-1');
});

test('영수증을 읽지 못하면 열지 않고 다시 확인한다', async () => {
  const { server, store, view, end } = setup();
  await store.load();
  end({ trip_status: 'COMPLETED', alighted_at: AT, share_id: 'S-1' });
  server.onGet = async (path) => {
    if (path.endsWith('/receipt')) throw new ApiError(0, 'NETWORK', '끊김');
  };
  await store.load();
  assert.deepEqual([view().over, fareTripOf(view()), watchOf(view()).every], ['COMPLETED', null, 15_000]);
});

test('타지 않았거나 중단된 운행은 요금 화면을 저절로 열지 않는다', async () => {
  for (const [trip, status] of [[{ trip_status: 'COMPLETED', boarded_at: null }, 'NO_SHOW'], [{ trip_status: 'INTERRUPTED' }, 'BOARDED']] as const) {
    const { store, view, end } = setup();
    await store.load();
    end({ ...trip, share_id: 'S-1' }, status);
    await store.load();
    assert.deepEqual([view().stage, fareTripOf(view()), watchOf(view()).every], ['OVER', null, null]);
  }
});

test('타지 않은 것으로 처리되면 그렇게 알린다', async () => {
  const { server, store, view } = setup();
  server.current.my_ride.status = 'NO_SHOW';
  await store.load();
  assert.equal(view().over, 'NO_SHOW');
});

test('탑승 인원에서 타지 않았거나 내린 승객을 뺀다', async () => {
  const { server, store, view, person } = setup();
  server.boarding.passengers = [person(ME), person('P-2', 'NO_SHOW'), person('P-3', 'ALIGHTED'), person('P-4')];
  await store.load();
  assert.equal(boardedCount(view().ride), 2);
  assert.equal(boardingTitle(view().ride), '탑승 확인');
  server.boarding.passengers = [person(ME), person('P-4')];
  await store.load();
  assert.equal(boardingTitle(view().ride), '모두 탑승했어요');
});

test('미탑승 신고는 출발했고 내가 탄 것으로 되어 있을 때만 한다', async () => {
  const { server, store, view } = setup();
  await store.load();
  assert.equal(canReport(view()), true);
  server.current.trip.status = 'ASSIGNED';
  await store.load();
  assert.deepEqual([view().stage, canReport(view())], ['BOARDING', false]);
  server.current.my_ride.status = 'ALIGHTED';
  await store.load();
  assert.equal(canReport(view()), false);
});

test('다른 호출의 알림에는 읽지 않고 이 호출의 새 알림과 재연결에는 다시 읽는다', async () => {
  const { store, count } = setup();
  await store.load();
  const reads = () => count('/customer/calls/current');
  const event = (scope_id: string, state_version: number) => ({ event_id: `${scope_id}${state_version}`, type: 'trip.started', occurred_at: AT, scope: 'CALL', scope_id, state_version, data: {} });
  const before = reads();
  store.onEvent(event('C-9', 9));
  store.onEvent(event(CALL, 5));
  assert.equal(reads(), before);
  store.onEvent(event(CALL, 6));
  assert.equal(reads(), before + 1);
  store.onEvent({ type: 'auth.ok', data: {} });
  assert.equal(reads(), before + 2);
});

test('하차지가 한 곳일 때만 이름을 제목에 쓴다', () => {
  const stop = (name: string) => ({ sequence: 1, name, eta: null });
  assert.equal(ridingTitle([stop('강남역')]), '강남역으로 가고 있어요');
  assert.equal(ridingTitle([stop('판교')]), '판교로 가고 있어요');
  assert.equal(ridingTitle([stop('서울')]), '서울로 가고 있어요');
  assert.equal(ridingTitle([stop('강남역'), stop('선릉역')]), '택시에 타고 있어요');
  assert.equal(ridingTitle([]), '택시에 타고 있어요');
});

test('지난 도착 예정 시각은 보여 주지 않는다', () => {
  assert.equal(stopTime(AT, Date.parse(AT) - 60_000), '22:00 도착 예정');
  assert.equal(stopTime(AT, Date.parse(AT) + 1), '도착 시각을 확인하고 있어요');
  assert.equal(stopTime(null, 0), '도착 시각을 확인하고 있어요');
});

test('좌석은 아는 값이 있을 때만 보여 준다', () => {
  assert.deepEqual([seatOf('REAR_RIGHT'), seatOf(null), seatOf('X')], ['뒷좌석 오른쪽', '', '']);
});

test('운행 중 화면이 확인된 동안에만 내 운행으로 인정한다', async () => {
  const { server, store, view } = setup();
  assert.equal(confirmedMe(store.get()), null);
  await store.load();
  assert.deepEqual(confirmedMe(store.get()), { call_id: CALL, trip_id: 'T-1', participant_id: ME });
  server.current.trip = null;
  await store.load();
  assert.equal(view().stage, 'CHECKING');
  assert.equal(confirmedMe(store.get()), null);
});

test('확인하는 중에 온 공유 답은 쓰지 않고 공유 창도 열지 않는다', async () => {
  const { server, store, view } = setup();
  await store.load();
  let reply = (_: object) => {};
  let saved: unknown = null;
  const share = createShare({
    request: (() => new Promise((resolve) => (reply = resolve))) as never,
    shelf: createShelf({ read: async () => null, write: async (next) => void (saved = next) }),
    getMe: () => confirmedMe(store.get()), now: () => Date.parse(AT),
  });
  const starting = share.start().then(() => '열림', (e: ApiError) => e.code);
  await new Promise((resolve) => setTimeout(resolve));
  server.current.trip = null;
  await store.load();
  assert.equal(view().stage, 'CHECKING');
  reply({ share_id: 'L-1', share_url: 'https://share.example/#x', started_at: AT, expires_at: '2026-12-29T16:00:00Z' });
  assert.deepEqual([await starting, saved], ['CHANGED', null]);
});

test('요금을 기다리는 화면은 오래 걸릴 수 있을 때만 화살표로 나갈 수 있다', async () => {
  const { server, store, view, end } = setup();
  server.current.my_ride.status = 'ALIGHTED';
  await store.load();
  assert.equal(canLeaveWait(view()), true);
  end({ trip_status: 'IN_PROGRESS', alighted_at: AT });
  await store.load();
  assert.equal(canLeaveWait(view()), true);
  end({ trip_status: 'COMPLETED', alighted_at: AT });
  await store.load();
  assert.equal(canLeaveWait(view()), false);
  server.trip.share_id = 'S-1';
  server.receipt.is_billing_held = true;
  await store.load();
  assert.equal(canLeaveWait(view()), true);
});

test('같은 일행이 아직 타고 있을 때만 동승자를 말하고, 운행이 끝나야 요금을 계산한다고 한다', async () => {
  const { server, store, view, end } = setup();
  const says = (canAlarm = true) => JSON.stringify(waitText(view(), canAlarm));
  server.current.my_ride.status = 'ALIGHTED';
  await store.load();
  assert.match(says(), /동승자 이동 중/);
  assert.match(says(), /마지막 일행이 내리면/);
  end({ trip_status: 'IN_PROGRESS', alighted_at: AT });
  await store.load();
  assert.equal(view().over, 'ALIGHTED');
  assert.doesNotMatch(says(), /동승자|일행|계산 중/);
  end({ trip_status: 'COMPLETED', alighted_at: AT });
  await store.load();
  assert.match(says(), /최종 요금 계산 중/);
  assert.doesNotMatch(says(), /운행이 끝나면/);
  assert.doesNotMatch(says(), /동승자|일행/);
  server.trip.share_id = 'S-1';
  server.receipt.is_billing_held = true;
  await store.load();
  assert.match(says(), /아직 내지 않아도 돼요/);
  assert.match(says(), /알림으로 알려드려요/);
  assert.doesNotMatch(says(false), /알림/);
  assert.match(says(false), /이용 내역에서/);
  assert.doesNotMatch(says(), /계산 중/);
});
