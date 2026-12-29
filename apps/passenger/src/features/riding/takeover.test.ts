import assert from 'node:assert/strict';
import { beforeEach, mock, test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import type { Passenger, View } from './ride.ts';
import { capText, createTakeover, noticeText } from './takeover.ts';

type Answer = any;
type Waiting = { method: string; resolve: (data: Answer) => void; reject: (e: unknown) => void };
const TAKE = 'TAKE_OVER_REPRESENTATIVE';
const READ = '/customer/calls/C-1/recovery-options';
const SEND = '/customer/calls/C-1/recovery-decisions';
const VEHICLE = { plate_number: '서울 32바 4829', model: '쏘나타', taxi_type: 'MEDIUM', color: '파란색' };

const person = (participant_id: string, status: Passenger['status']): Passenger => ({ participant_id, display_name: '김윤서', seat: null, status, arrived_at: null });
const boarding = ({ tripId = 'T-1', me = 'BOARDED', others = ['NO_SHOW', 'BOARDED'], vehicle = VEHICLE }: { tripId?: string; me?: Passenger['status']; others?: Passenger['status'][]; vehicle?: typeof VEHICLE } = {}): View => ({
  stage: 'BOARDING',
  ride: {
    me: { call_id: 'C-1', trip_id: tripId, participant_id: 'P-1' }, hasDeparted: false, isBoarded: me === 'BOARDED', isPinChecked: true, vehicle,
    passengers: [person('P-1', me), ...others.map((status, i) => person(`P-${i + 2}`, status))], stops: [], pickup: { name: 'B구역', bay_name: '3번 칸', entrance_name: null }, pin: '4829',
  },
});
const riding = (): View => {
  const { ride } = boarding() as Extract<View, { stage: 'BOARDING' }>;
  return { stage: 'RIDING', ride: { ...ride, hasDeparted: true } };
};
const checking: View = { stage: 'CHECKING' };
const alighted: View = { stage: 'OVER', over: 'ALIGHTED', tripId: 'T-1', shareId: null };
const completed: View = { stage: 'OVER', over: 'COMPLETED', tripId: 'T-1', shareId: null };

const offer = (patch: object = {}) => ({
  call_id: 'C-1', trip_id: 'T-1', state_version: 3, situation: 'REPRESENTATIVE_NO_SHOW', remaining_passenger_count: 1, party_fare_estimate_krw: null,
  party_fare_cap_krw: 15800, options: [TAKE], decide_by: null, ...patch,
});
const settled = (patch: object = {}) => offer({ state_version: 4, situation: 'NONE', options: [], ...patch });
const done = (patch: object = {}) => ({ call_id: 'C-1', trip_id: 'T-1', decision: TAKE, call_status: 'BOARDED', representative_participant_id: 'P-1', state_version: 4, ...patch });
const fail = (status: number, code = 'X') => () => { throw new ApiError(status, code, '실패'); };

beforeEach(() => {
  mock.timers.reset();
  mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 0 });
});

const settle = async () => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};
const pass = async (ms: number) => {
  for (let left = ms; left > 0; left -= 1000) {
    mock.timers.tick(Math.min(left, 1000));
    await settle();
  }
};

function setup(view: View | null = boarding()) {
  let keys = 0;
  const waiting: Waiting[] = [];
  const at = {
    view, reads: 0, sent: [] as { key: string; body: Answer }[], rechecks: 0, holds: '' as '' | 'GET' | 'POST', waiting,
    onRead: (() => offer()) as () => Answer, onSend: (() => done()) as () => Answer, onRecheck: () => {},
  };
  const takeover = createTakeover({
    callId: 'C-1', newKey: () => `key-${++keys}`, getView: () => at.view, tick: () => Date.now(),
    recheck: async () => { at.rechecks++; at.onRecheck(); },
    request: ((method: string, path: string, options: Answer) => {
      assert.equal(path, method === 'GET' ? READ : SEND);
      if (method === 'GET') at.reads++;
      else at.sent.push({ key: options.idempotencyKey, body: structuredClone(options.body) });
      if (at.holds === method) return new Promise((resolve, reject) => waiting.push({ method, resolve, reject }));
      return Promise.resolve().then(method === 'GET' ? at.onRead : at.onSend);
    }) as never,
  });
  const move = async (next: View | null) => {
    at.view = next;
    takeover.follow();
    await settle();
  };
  const state = () => takeover.get();
  const apply = async () => {
    takeover.open();
    void takeover.send(state().confirm!);
    await settle();
  };
  return { at, takeover, move, state, apply };
}

async function opened(view?: View, onRead?: () => Answer) {
  const all = setup(view);
  if (onRead) all.at.onRead = onRead;
  all.takeover.follow();
  all.takeover.show(true);
  await settle();
  return all;
}

async function lost(error: () => never = fail(0, 'NETWORK')) {
  const all = await opened();
  all.at.onSend = error;
  await all.apply();
  assert.equal(all.state().notice, 'UNKNOWN');
  return all;
}

test('출발 전에 내가 탔고 미탑승자가 있을 때만 읽는다', async () => {
  const off: (View | null)[] = [null, { stage: 'LOADING' }, checking, { stage: 'PICKUP' }, { stage: 'CALL' }, riding(), alighted, boarding({ me: 'WAITING' }), boarding({ others: ['BOARDED', 'WAITING'] })];
  for (const view of off) {
    const { at, takeover, state } = setup(view);
    takeover.follow();
    takeover.show(true);
    await pass(40_000);
    assert.deepEqual([at.reads, state().notice], [0, 'NONE'], JSON.stringify(view)?.slice(0, 60));
  }
  const { at, state } = await opened();
  assert.deepEqual([at.reads, state().notice], [1, 'OFFER']);
});

test('처음에 한 번, 15초마다, 탑승 상태가 바뀔 때, 화면으로 돌아올 때 읽는다', async () => {
  const { at, takeover, move } = await opened();
  await pass(14_000);
  assert.equal(at.reads, 1);
  await pass(1_000);
  assert.equal(at.reads, 2);
  await move(boarding());
  assert.equal(at.reads, 2);
  await move(boarding({ others: ['NO_SHOW', 'NO_SHOW'] }));
  assert.equal(at.reads, 3);
  takeover.show(false);
  await pass(40_000);
  assert.equal(at.reads, 3);
  takeover.show(true);
  await settle();
  assert.equal(at.reads, 4);
});

test('다른 일행만 빠졌으면 읽기만 하고 아무것도 보여 주지 않는다', async () => {
  for (const situation of ['NONE', 'OTHER_PARTY_CANCELED']) {
    const { at, takeover, state } = await opened(undefined, () => settled({ situation, options: ['FREE_CANCEL'] }));
    assert.deepEqual([at.reads, state().notice], [1, 'NONE']);
    takeover.open();
    assert.equal(state().confirm, null);
  }
});

test('조회가 오래 걸려도 겹쳐 읽지 않고, 그동안 생긴 일은 끝난 뒤 한 번만 읽는다', async () => {
  const { at, takeover, move } = setup();
  at.holds = 'GET';
  takeover.follow();
  takeover.show(true);
  await pass(20_000);
  await move(boarding({ others: ['NO_SHOW', 'NO_SHOW'] }));
  takeover.show(false);
  takeover.show(true);
  takeover.reload();
  await settle();
  assert.equal(at.reads, 1);
  at.waiting[0].resolve(offer());
  await settle();
  assert.equal(at.reads, 2);
  at.waiting[1].resolve(offer());
  await settle();
  assert.equal(at.reads, 2);
  assert.equal(takeover.get().notice, 'OFFER');
});

test('읽는 동안 조건을 벗어나면 늦은 답이 나타나지 않는다', async () => {
  for (const next of [riding(), alighted, checking, null, boarding({ tripId: 'T-2', others: ['BOARDED'] })])
    for (const isTold of [true, false]) {
      const { at, takeover, move, state } = setup();
      at.holds = 'GET';
      takeover.follow();
      takeover.show(true);
      if (isTold) await move(next);
      else at.view = next;
      at.waiting[0].resolve(offer());
      await settle();
      assert.deepEqual([state().notice, state().confirm], ['NONE', null], `${next?.stage} ${isTold}`);
    }
});

test('보이던 안내와 확인 화면은 조건을 벗어나는 즉시 사라진다', async () => {
  for (const next of [riding(), alighted, completed, checking, null, boarding({ others: ['BOARDED'] })]) {
    const { takeover, move, state } = await opened();
    takeover.open();
    assert.notEqual(state().confirm, null);
    await move(next);
    assert.deepEqual([state().notice, state().confirm], ['NONE', null], next?.stage);
  }
});

test('다른 호출이나 다른 운행의 답은 쓰지 않고 탑승 상태를 다시 읽는다', async () => {
  for (const patch of [{ call_id: 'C-2' }, { trip_id: 'T-2' }]) {
    const { at, state } = await opened(undefined, () => offer(patch));
    assert.deepEqual([state().notice, at.rechecks], ['NONE', 1]);
  }
});

test('이미 본 것보다 옛 버전의 답은 버린다', async () => {
  const { at, state } = await opened(undefined, () => settled({ state_version: 9 }));
  at.onRead = () => offer({ state_version: 8 });
  await pass(15_000);
  assert.deepEqual([at.reads, state().notice], [2, 'NONE']);
});

test('거절되면 지우고 탑승 상태를 다시 읽되, 두 조회가 서로를 쉬지 않고 부르지 않는다', async () => {
  for (const status of [403, 404, 409]) {
    const { at, takeover, move, state } = await opened();
    takeover.open();
    at.onRead = fail(status);
    at.onRecheck = () => {
      at.view = checking;
      takeover.follow();
      at.view = boarding();
      takeover.follow();
    };
    await pass(15_000);
    assert.deepEqual([state().notice, state().confirm, state().isFailed], ['NONE', null, false]);
    assert.deepEqual([at.reads, at.rechecks], [2, 1], `${status}`);
    await pass(14_000);
    assert.equal(at.reads, 2);
    await pass(16_000);
    assert.ok(at.reads <= 4 && at.rechecks <= 3, `${at.reads} ${at.rechecks}`);
    const before = at.reads;
    at.onRead = () => offer();
    await move(boarding({ others: ['NO_SHOW', 'NO_SHOW'] }));
    assert.deepEqual([at.reads, state().notice], [before + 1, 'OFFER']);
  }
});

test('그 밖의 실패는 보이던 것을 두고 다시 불러오기를 알린다', async () => {
  const { at, takeover, state } = await opened();
  at.onRead = fail(500);
  await pass(15_000);
  assert.deepEqual([state().notice, state().isFailed, at.rechecks], ['OFFER', true, 0]);
  at.onRead = () => offer();
  takeover.reload();
  await settle();
  assert.equal(state().isFailed, false);
});

test('선택지와 상황에 맞는 안내를 보여 준다', async () => {
  const { at, state } = await opened(undefined, () => offer({ options: [] }));
  assert.equal(state().notice, 'WAITING');
  assert.deepEqual(noticeText('WAITING'), { title: '기사님이 일행의 탑승을 확인하고 있어요' });
  at.onRead = () => offer({ options: ['FREE_CANCEL', TAKE] });
  await pass(15_000);
  assert.equal(state().notice, 'OFFER');
  assert.deepEqual(noticeText('OFFER'), { title: '대표가 타지 않았어요', note: '일행 중 한 명이 대표를 이어받아야 출발할 수 있어요.', button: '대표 이어받기' });
  at.onRead = () => settled();
  await pass(15_000);
  assert.equal(state().notice, 'SETTLED');
  assert.deepEqual(noticeText('SETTLED'), { title: '대표가 정해졌어요', note: '기사님의 출발을 기다려 주세요' });
  assert.deepEqual(noticeText('MINE'), { title: '대표가 되었어요', note: '기사님의 출발을 기다려 주세요' });
  assert.deepEqual(noticeText('UNKNOWN'), { title: '처리됐는지 확인하지 못했어요', button: '다시 확인' });
  assert.equal(noticeText('NONE'), null);
});

test('앱을 다시 켠 뒤에는 누가 대표인지 추측하지 않는다', async () => {
  const { state } = await opened(undefined, () => settled());
  assert.equal(state().notice, 'NONE');
});

test('상한이 없으면 0원이 아니라 요금 상한 없음이다', () => {
  assert.equal(capText(null), '요금 상한 없음');
  assert.equal(capText(15800), '15,800원');
  assert.equal(capText(0), '0원');
});

test('확인한 인원과 상한을 보낸다. 상한이 없으면 null을 보낸다', async () => {
  for (const cap of [15800, null]) {
    const { at, apply, state } = await opened(undefined, () => offer({ party_fare_cap_krw: cap, remaining_passenger_count: 2 }));
    at.onRead = () => settled();
    await apply();
    assert.deepEqual(at.sent, [{ key: 'key-1', body: { decision: TAKE, state_version: 3, confirmed_headcount: 2, confirmed_cap_krw: cap } }]);
    assert.deepEqual([state().notice, state().confirm, at.rechecks, at.reads], ['MINE', null, 1, 2]);
    await pass(15_000);
    assert.equal(state().notice, 'MINE');
  }
});

test('돌아가면 보내지 않고, 두 번 눌러도 한 번만 보낸다', async () => {
  const { at, takeover, state } = await opened();
  takeover.open();
  takeover.close();
  assert.deepEqual([state().confirm, at.sent.length], [null, 0]);
  at.holds = 'POST';
  takeover.open();
  const shown = state().confirm!;
  void takeover.send(shown);
  void takeover.send(shown);
  void takeover.retry();
  takeover.close();
  await settle();
  assert.deepEqual([at.sent.length, state().isBusy, state().confirm], [1, true, shown]);
});

test('보고 있는 동안 내용이 바뀌면 바뀐 값을 보여 주고 다시 확인받는다', async () => {
  const { at, takeover, move, state } = await opened();
  takeover.open();
  const old = state().confirm!;
  at.onRead = () => offer({ state_version: 4 });
  await pass(15_000);
  assert.equal(state().isChanged, false);
  at.onRead = () => offer({ state_version: 5, party_fare_cap_krw: null, remaining_passenger_count: 2 });
  await pass(15_000);
  assert.deepEqual([state().confirm!.cap, state().confirm!.headcount, state().isChanged], [null, 2, true]);
  void takeover.send(old);
  assert.equal(at.sent.length, 0);
  takeover.close();
  takeover.open();
  assert.equal(state().isChanged, false);
  await move(boarding({ vehicle: { ...VEHICLE, plate_number: '서울 33바 1111' } }));
  assert.deepEqual([state().confirm!.vehicle.plate_number, state().isChanged], ['서울 33바 1111', true]);
  void takeover.send(state().confirm!);
  assert.equal(at.sent[0].body.state_version, 5);
});

test('이어받을 수 없게 되면 확인 화면을 닫는다', async () => {
  for (const next of [offer({ options: [] }), settled()]) {
    const { at, takeover, state } = await opened();
    takeover.open();
    at.onRead = () => next;
    await pass(15_000);
    assert.equal(state().confirm, null);
  }
});

test('성공한 뒤 신청 전의 조회나 옛 버전의 답이 와도 버튼이 다시 나타나지 않는다', async () => {
  const { at, takeover, state } = await opened();
  takeover.open();
  at.holds = 'GET';
  takeover.reload();
  void takeover.send(state().confirm!);
  await settle();
  assert.equal(state().notice, 'MINE');
  at.waiting[0].resolve(offer({ state_version: 99 }));
  await settle();
  assert.deepEqual([state().notice, at.waiting.length], ['MINE', 2]);
  at.waiting[1].resolve(offer({ state_version: 3 }));
  await settle();
  assert.equal(state().notice, 'MINE');
  takeover.open();
  assert.equal(state().confirm, null);
});

test('다른 사람이 먼저 이어받으면 알리고 자동으로 다시 신청하지 않는다', async () => {
  for (const code of ['STATE_VERSION_CONFLICT', 'RECOVERY_OPTION_UNAVAILABLE']) {
    const { at, apply, state } = await opened();
    at.onSend = fail(409, code);
    at.onRead = () => settled();
    await apply();
    assert.deepEqual([state().confirm, state().message, state().notice], [null, '상황이 바뀌었어요. 다시 확인해 주세요', 'SETTLED']);
    await pass(60_000);
    assert.equal(at.sent.length, 1);
  }
});

test('답이 내 신청의 것이 아니면 성공으로 보지 않는다', async () => {
  for (const patch of [{ representative_participant_id: 'P-2' }, { trip_id: 'T-2' }, { call_id: 'C-2' }, { decision: 'FREE_CANCEL' }]) {
    const { at, apply, state } = await opened();
    at.onSend = () => done(patch);
    await apply();
    assert.notEqual(state().notice, 'MINE', JSON.stringify(patch));
    assert.equal(at.sent.length, 1);
  }
});

test('응답을 못 받으면 같은 키와 본문으로 다시 확인한다', async () => {
  for (const error of [fail(0, 'NETWORK'), fail(502, 'UNKNOWN'), fail(200, 'UNKNOWN')]) {
    const { at, takeover, state } = await lost(error);
    assert.equal(state().confirm, null);
    takeover.open();
    assert.equal(state().confirm, null);
    at.onRead = () => settled();
    await pass(15_000);
    assert.equal(state().notice, 'UNKNOWN');
    at.onSend = () => done();
    void takeover.retry();
    void takeover.retry();
    await settle();
    assert.equal(at.sent.length, 2);
    assert.deepEqual(at.sent[1], at.sent[0]);
    assert.equal(state().notice, 'MINE');
  }
});

test('다시 확인했더니 처리되지 않았으면 버리고 다시 조회한다', async () => {
  const { at, takeover, state } = await lost();
  at.onSend = fail(409, 'STATE_VERSION_CONFLICT');
  at.onRead = () => settled();
  void takeover.retry();
  await settle();
  assert.deepEqual([state().notice, state().message], ['SETTLED', '상황이 바뀌었어요. 다시 확인해 주세요']);
  void takeover.retry();
  await settle();
  assert.equal(at.sent.length, 2);
});

test('상태 확인 중에는 숨기고 보내지 않다가 같은 운행으로 돌아오면 다시 보여 준다', async () => {
  const { at, takeover, move, state } = await lost();
  await move(checking);
  assert.equal(state().notice, 'NONE');
  void takeover.retry();
  await settle();
  assert.equal(at.sent.length, 1);
  await move(boarding());
  assert.equal(state().notice, 'UNKNOWN');
  at.onSend = () => done();
  void takeover.retry();
  await settle();
  assert.deepEqual([at.sent[1], state().notice], [at.sent[0], 'MINE']);
});

test('출발, 하차, 운행 종료, 로그인 변경, 운행 변경이 확인되면 버리고 다시 보내지 않는다', async () => {
  for (const next of [riding(), alighted, completed, null, boarding({ tripId: 'T-2' })]) {
    const { at, takeover, move, state } = await lost();
    at.onRead = () => settled({ trip_id: 'T-2', state_version: 1 });
    await move(next);
    assert.equal(state().notice, 'NONE', next?.stage);
    void takeover.retry();
    await move(boarding());
    void takeover.retry();
    await settle();
    assert.notEqual(state().notice, 'UNKNOWN');
    assert.equal(at.sent.length, 1);
  }
});

test('응답을 기다리는 동안 상황이 바뀌면 늦은 답을 쓰지 않는다', async () => {
  for (const next of [riding(), alighted, null, boarding({ tripId: 'T-2', others: ['BOARDED'] })])
    for (const answer of ['성공', '유실', '거절'])
      for (const isTold of [true, false]) {
        const { at, apply, move, state } = await opened();
        at.holds = 'POST';
        await apply();
        if (isTold) await move(next);
        else at.view = next;
        if (answer === '성공') at.waiting[0].resolve(done());
        else at.waiting[0].reject(new ApiError(answer === '유실' ? 0 : 409, 'X', '실패'));
        await settle();
        assert.deepEqual([state().notice, state().confirm, state().message, state().isBusy], ['NONE', null, '', false], `${next?.stage} ${answer}`);
      }
});

test('보내는 중에 조회가 먼저 바뀌어도 내 신청의 결과를 기다린다', async () => {
  const { at, takeover, apply, state } = await opened();
  at.holds = 'POST';
  await apply();
  at.onRead = () => settled();
  takeover.reload();
  await settle();
  assert.deepEqual([state().isBusy, state().notice], [true, 'UNKNOWN']);
  assert.notEqual(state().confirm, null);
  at.waiting[0].resolve(done());
  await settle();
  assert.deepEqual([state().notice, state().confirm], ['MINE', null]);
});

test('상태 확인 중에 온 성공은 같은 운행으로 돌아왔을 때 보여 준다', async () => {
  const { at, apply, move, state } = await opened();
  at.holds = 'POST';
  await apply();
  await move(checking);
  at.waiting[0].resolve(done());
  await settle();
  assert.equal(state().notice, 'NONE');
  at.onRead = () => settled();
  await move(boarding());
  assert.equal(state().notice, 'MINE');
});
