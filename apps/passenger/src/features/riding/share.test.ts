import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import { createShare, createShelf, type Shared } from './share.ts';

const NOW = Date.parse('2026-12-29T13:00:00Z');
const ME = { call_id: 'C-1', trip_id: 'T-1', participant_id: 'P-1' };
const MADE = { share_id: 'L-1', share_url: 'https://share.example/#x', started_at: '2026-12-29T13:00:00Z', expires_at: '2026-12-29T16:00:00Z' };
const RECORD: Shared = { ...ME, ...MADE };

function setup(saved: Shared | null = null) {
  const world = { saved, me: ME as typeof ME | null, now: NOW, asked: [] as string[], onAsk: (async () => {}) as () => Promise<void> };
  const share = createShare({
    request: (async (method: string, path: string) => {
      world.asked.push(`${method} ${path}`);
      await world.onAsk();
      return { ...MADE, scope: ['MY_LOCATION', 'VEHICLE'] };
    }) as never,
    shelf: createShelf({ read: async () => world.saved, write: async (next) => void (world.saved = next) }),
    getMe: () => world.me,
    now: () => world.now,
  });
  return { world, share, shown: () => share.get().record };
}

test('시작하면 저장하고, 앱을 다시 열어도 공유 중으로 보인다', async () => {
  const { world, share, shown } = setup();
  await share.start();
  assert.deepEqual([shown(), world.saved], [RECORD, RECORD]);
  const again = setup(world.saved);
  await again.share.load();
  assert.deepEqual(again.shown(), RECORD);
});

test('다른 호출, 운행, 계정의 공유 기록은 쓰지 않는다', async () => {
  for (const other of [{ call_id: 'C-2' }, { trip_id: 'T-2' }, { participant_id: 'P-2' }]) {
    const { share, shown } = setup({ ...RECORD, ...other });
    await share.load();
    assert.equal(shown(), null);
  }
});

test('운행이 바뀌면 보여 주던 공유 기록도 쓰지 않는다', async () => {
  const { world, share, shown } = setup(RECORD);
  await share.load();
  world.me = { ...ME, trip_id: 'T-2' };
  assert.equal(shown(), null);
});

test('계정이나 운행이 바뀐 뒤 온 시작·종료 답은 기록을 바꾸지 않는다', async () => {
  const other = { ...RECORD, trip_id: 'T-2', share_id: 'L-2' };
  for (const act of ['start', 'stop'] as const) {
    for (const me of [null, { ...ME, trip_id: 'T-2' }, { ...ME, participant_id: 'P-2' }]) {
      const { world, share } = setup(RECORD);
      await share.load();
      world.onAsk = async () => {
        world.me = me;
        world.saved = other;
      };
      await share[act]().catch(() => {});
      assert.deepEqual(world.saved, other);
    }
  }
});

test('종료에 실패하면 공유 중으로 두고, 이미 없는 링크면 지운다', async () => {
  const { world, share, shown } = setup(RECORD);
  await share.load();
  world.onAsk = async () => {
    throw new ApiError(0, 'NETWORK', '끊김');
  };
  await assert.rejects(share.stop());
  assert.deepEqual([shown(), world.saved], [RECORD, RECORD]);
  world.onAsk = async () => {
    throw new ApiError(404, 'SHARE_LINK_NOT_FOUND', '없음');
  };
  await share.stop();
  assert.deepEqual([shown(), world.saved], [null, null]);
});

test('종료하면 지운다', async () => {
  const { world, share, shown } = setup(RECORD);
  await share.load();
  await share.stop();
  assert.deepEqual([shown(), world.saved, world.asked], [null, null, ['DELETE /customer/share-links/L-1']]);
});

test('만료되면 공유가 끝난 것이고 저장한 기록도 지운다', async () => {
  const { world, share, shown } = setup(RECORD);
  await share.load();
  world.now = Date.parse(RECORD.expires_at);
  assert.equal(shown(), null);
  await share.load();
  assert.equal(world.saved, null);
});

test('내리거나 운행이 끝나면 이 운행의 기록만 지운다', async () => {
  const one = setup(RECORD);
  await one.share.load();
  one.world.me = null;
  await one.share.forget(ME);
  assert.equal(one.world.saved, null);
  const two = setup({ ...RECORD, call_id: 'C-2' });
  await two.share.forget(ME);
  assert.notEqual(two.world.saved, null);
});

test('확인 중이라 내 운행을 모르면 저장한 기록을 지우지 않는다', async () => {
  const { world, share } = setup(RECORD);
  world.me = null;
  await share.load();
  assert.deepEqual(world.saved, RECORD);
});

test('저장하지 못해도 이번 화면에서는 공유 중으로 보인다', async () => {
  const share = createShare({ request: (async () => MADE) as never, shelf: createShelf({ read: async () => null, write: async () => { throw new Error('저장 실패'); } }), getMe: () => ME, now: () => NOW });
  await share.start();
  assert.deepEqual(share.get().record, RECORD);
});

test('참가자를 모르면 저장한 기록을 지우지 않는다', async () => {
  const { world, share } = setup(RECORD);
  world.me = null;
  await share.forget(null);
  assert.deepEqual(world.saved, RECORD);
});

test('다른 사람의 기록은 만료돼도 지우지 않는다', async () => {
  const other = { ...RECORD, participant_id: 'P-2', expires_at: '2026-12-29T12:00:00Z' };
  const { world, share } = setup(other);
  await share.load();
  assert.deepEqual(world.saved, other);
});

test('종료 답이 확인 중에 와도 끝난 기록은 지운다', async () => {
  const { world, share, shown } = setup(RECORD);
  await share.load();
  world.onAsk = async () => void (world.me = null);
  await share.stop();
  world.me = ME;
  await share.load();
  assert.deepEqual([shown(), world.saved], [null, null]);
});

test('확인 중에는 공유 기록을 감추고, 같은 운행으로 확인되면 다시 보인다', async () => {
  const { world, share, shown } = setup(RECORD);
  await share.load();
  world.saved = null;
  world.me = null;
  assert.equal(shown(), null);
  world.me = ME;
  assert.deepEqual(shown(), RECORD);
});

const OTHER_ME = { ...ME, participant_id: 'P-2' };
const OTHER: Shared = { ...RECORD, ...OTHER_ME, share_id: 'L-2' };
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));

function twoAccounts(saved: Shared | null) {
  const disk = { saved, waits: [] as (() => void)[], isSlow: false };
  const pause = () => (disk.isSlow ? new Promise<void>((resolve) => disk.waits.push(resolve)) : Promise.resolve());
  const shelf = createShelf({
    read: async () => {
      const found = disk.saved;
      await pause();
      return found;
    },
    write: async (next) => {
      await pause();
      disk.saved = next;
    },
  });
  const make = (me: typeof ME, share_id: string) => {
    const account = { me: me as typeof ME | null };
    return { account, share: createShare({ request: (async () => ({ ...MADE, share_id })) as never, shelf, getMe: () => account.me, now: () => NOW }) };
  };
  const finish = async () => {
    disk.isSlow = false;
    for (let i = 0; i < 5; i++) {
      disk.waits.splice(0).reverse().forEach((go) => go());
      await settle();
    }
  };
  return { disk, one: make(ME, 'L-1'), two: make(OTHER_ME, 'L-2'), finish };
}

test('저장하는 동안 계정이 바뀌면 공유 창을 열 기록을 주지 않고, 새 계정의 기록이 남는다', async () => {
  const { disk, one, two, finish } = twoAccounts(null);
  disk.isSlow = true;
  const old = one.share.start().then(() => '열림', (e: ApiError) => e.code);
  await settle();
  one.account.me = null;
  const fresh = two.share.start();
  await settle();
  await finish();
  assert.equal(await old, 'CHANGED');
  await fresh;
  assert.deepEqual(disk.saved, OTHER);
});

test('이전 계정의 기록을 지우는 동안 새 계정이 저장해도 새 기록이 남는다', async () => {
  const { disk, one, two, finish } = twoAccounts(RECORD);
  disk.isSlow = true;
  one.account.me = null;
  const forgetting = one.share.forget(ME);
  await settle();
  const starting = two.share.start();
  await settle();
  await finish();
  await Promise.all([forgetting, starting]);
  assert.deepEqual(disk.saved, OTHER);
});

test('저장 차례를 기다리는 동안 계정이 바뀌면 이전 계정의 기록을 쓰지 않는다', async () => {
  const { disk, one, two, finish } = twoAccounts(OTHER);
  disk.isSlow = true;
  const loading = two.share.load();
  await settle();
  const old = one.share.start().then(() => '열림', (e: ApiError) => e.code);
  await settle();
  one.account.me = null;
  await finish();
  await loading;
  assert.equal(await old, 'CHANGED');
  assert.deepEqual(disk.saved, OTHER);
});

function reopened(disk: { saved: Shared | null; write?: () => Promise<void> }) {
  const shelf = createShelf({ read: async () => disk.saved, write: async (next) => { await disk.write?.(); disk.saved = next; } });
  const gate = { reply: () => {} };
  const make = () => createShare({ request: (() => new Promise((resolve) => (gate.reply = () => resolve({ ...MADE })))) as never, shelf, getMe: () => ME, now: () => NOW });
  return { gate, first: make(), second: make() };
}

test('종료를 기다리는 동안 화면을 다시 열어도, 종료되면 바로 공유 중 표시가 사라진다', async () => {
  const disk = { saved: RECORD as Shared | null };
  const { gate, first, second } = reopened(disk);
  const leave = first.subscribe(() => {});
  await first.load();
  const stopping = first.stop();
  await settle();
  leave();
  let changes = 0;
  second.subscribe(() => void changes++);
  await second.load();
  assert.deepEqual(second.get().record, RECORD);
  const before = changes;
  gate.reply();
  await stopping;
  assert.deepEqual([disk.saved, second.get().record, changes - before], [null, null, 1]);
});

test('이전 화면의 종료가 끝나도 새로 시작한 다른 공유는 그대로 둔다', async () => {
  const disk = { saved: RECORD as Shared | null };
  const { gate, first, second } = reopened(disk);
  await first.load();
  const stopping = first.stop();
  await settle();
  const fresh = { ...RECORD, share_id: 'L-9' };
  disk.saved = fresh;
  second.subscribe(() => {});
  await second.load();
  gate.reply();
  await stopping;
  assert.deepEqual([disk.saved, second.get().record], [fresh, fresh]);
});

test('저장한 기록을 지우지 못하면 다시 연 화면은 공유 중으로 두고, 다시 종료할 수 있다', async () => {
  const disk = { saved: RECORD as Shared | null, write: (async () => { throw new Error('저장 실패'); }) as (() => Promise<void>) | undefined };
  const { gate, first, second } = reopened(disk);
  await first.load();
  const stopping = first.stop();
  await settle();
  second.subscribe(() => {});
  await second.load();
  gate.reply();
  await stopping;
  assert.deepEqual(second.get().record, RECORD);
  disk.write = undefined;
  const again = second.stop();
  await settle();
  gate.reply();
  await again;
  assert.deepEqual([disk.saved, second.get().record], [null, null]);
});

function overlapped(saved: Shared | null) {
  const disk = { saved };
  const shelf = createShelf({ read: async () => disk.saved, write: async (next) => void (disk.saved = next) });
  const replies: Record<string, () => void> = {};
  const make = () => createShare({
    request: ((method: string) => new Promise((resolve) => (replies[method] = () => resolve({ ...MADE })))) as never, shelf, getMe: () => ME, now: () => NOW,
  });
  return { disk, replies, first: make(), second: make() };
}

test('시작 답을 기다리는 동안 다른 화면이 같은 링크를 종료하면, 끝난 링크를 저장하지도 돌려주지도 않는다', async () => {
  const { disk, replies, first, second } = overlapped(RECORD);
  await first.load();
  const stopping = first.stop();
  const starting = second.start();
  await settle();
  replies.DELETE();
  await stopping;
  replies.POST();
  await assert.rejects(starting, { code: 'ENDED' });
  assert.deepEqual([disk.saved, second.get().record], [null, null]);
});

test('시작한 링크를 저장하는 사이에 종료돼도, 끝난 링크를 남기지 않는다', async () => {
  const { disk, replies, first, second } = overlapped(RECORD);
  await first.load();
  const stopping = first.stop();
  const starting = second.start();
  await settle();
  replies.DELETE();
  replies.POST();
  await Promise.all([stopping, assert.rejects(starting, { code: 'ENDED' })]);
  assert.deepEqual([disk.saved, second.get().record], [null, null]);
});
