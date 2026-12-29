import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import { createShare, type Shared } from './share.ts';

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
    shelf: { read: async () => world.saved, write: async (next) => void (world.saved = next) },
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
  const unknown = setup(RECORD);
  unknown.world.me = null;
  await unknown.share.forget({ call_id: 'C-1', trip_id: 'T-1' });
  assert.equal(unknown.world.saved, null);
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
  const share = createShare({ request: (async () => MADE) as never, shelf: { read: async () => null, write: async () => { throw new Error('저장 실패'); } }, getMe: () => ME, now: () => NOW });
  await share.start();
  assert.deepEqual(share.get().record, RECORD);
});
