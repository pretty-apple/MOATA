import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError } from '../../../../packages/shared/src/api.ts';
import type { Assigned } from './assignment.ts';
import { createGuide, isGuideOf, isMoveBlocked, type Guide } from './guide.ts';

const ASSIGNMENT = { call_id: 'C 1', is_pickup_blocked: false, pickup: { pickup_zone_id: 'B', name: 'B구역', bay_id: 'B-3' }, vehicle: { plate_number: '서울 32바 4829' } } as Assigned;
const GUIDE: Guide = {
  pickup: { pickup_zone_id: 'B', name: 'B구역', bay_id: 'B-3', bay_name: '3번 칸', lat: 37.5154, lng: 127.0731 }, sign_text: 'B', walk_seconds: 240, walk_polyline: null,
  vehicle: { plate_number: '서울 32바 4829', model: null, taxi_type: 'MEDIUM', color: null }, vehicle_location: null, is_path_blocked: false,
};

function setup() {
  const server = { answer: GUIDE as Guide | ApiError, paths: [] as string[], rechecks: 0, locate: async (): Promise<{ lat: number; lng: number } | null> => null };
  const guide = createGuide({
    request: (async (_: string, path: string) => {
      server.paths.push(path);
      if (server.answer instanceof Error) throw server.answer;
      return server.answer;
    }) as never,
    assignment: ASSIGNMENT, onDoubt: () => void server.rechecks++, locate: () => server.locate(),
  });
  guide.open();
  return { server, guide };
}

test('배정과 안내 중 하나라도 막혔다고 하면 이동 안내를 멈추고, 둘 다 풀리면 다시 연다', () => {
  const blocked = { ...GUIDE, is_path_blocked: true };
  assert.equal(isMoveBlocked(ASSIGNMENT, GUIDE), false);
  assert.equal(isMoveBlocked(ASSIGNMENT, null), false);
  assert.equal(isMoveBlocked(ASSIGNMENT, blocked), true);
  assert.equal(isMoveBlocked({ ...ASSIGNMENT, is_pickup_blocked: true }, GUIDE), true);
  assert.equal(isMoveBlocked({ ...ASSIGNMENT, is_pickup_blocked: true }, null), true);
});

test('다시 조회해 막힘이 풀리면 안내가 돌아온다', async () => {
  const { server, guide } = setup();
  server.answer = { ...GUIDE, is_path_blocked: true };
  await guide.load();
  assert.equal(isMoveBlocked(ASSIGNMENT, guide.get().guide), true);
  server.answer = GUIDE;
  await guide.refresh();
  assert.equal(isMoveBlocked(ASSIGNMENT, guide.get().guide), false);
  assert.equal(server.paths[0], '/customer/calls/C%201/pickup-guide');
});

test('위치를 알면 함께 보내고, 모르거나 찾지 못해도 안내는 받는다', async () => {
  const { server, guide } = setup();
  await guide.load();
  server.locate = async () => ({ lat: 37.5164, lng: 127.0731 });
  await guide.load();
  server.locate = async () => { throw new Error('위치 꺼짐'); };
  await guide.load();
  const path = '/customer/calls/C%201/pickup-guide';
  assert.deepEqual(server.paths, [path, `${path}?lat=37.5164&lng=127.0731`, path]);
  assert.deepEqual([guide.get().guide, guide.get().error], [GUIDE, '']);
});

test('안내가 배정과 다르거나 권한·배정이 없으면 안내를 보류하고 배정부터 다시 확인한다', async () => {
  for (const answer of [{ ...GUIDE, vehicle: { ...GUIDE.vehicle, plate_number: '다른 차' } }, new ApiError(403, 'X', ''), new ApiError(404, 'X', ''), new ApiError(409, 'X', '')]) {
    const { server, guide } = setup();
    await guide.load();
    server.answer = answer;
    await guide.load();
    assert.deepEqual([guide.get().guide, guide.get().isHeld, server.rechecks], [null, true, 1]);
    server.answer = GUIDE;
    await guide.load();
    assert.deepEqual([guide.get().guide, guide.get().isHeld, guide.get().error], [GUIDE, false, '']);
  }
});

test('안내 조회만 실패하면 보던 안내와 배정을 그대로 둔다', async () => {
  const { server, guide } = setup();
  await guide.load();
  server.answer = new ApiError(503, 'X', '실패');
  await guide.load();
  assert.deepEqual([guide.get().guide, guide.get().isHeld, guide.get().error, server.rechecks], [GUIDE, false, '실패', 0]);
});

test('구역·칸·차량이 모두 배정과 같을 때만 맞다. 배정의 칸을 모르면 차량만 견준다', () => {
  assert.equal(isGuideOf(GUIDE, ASSIGNMENT), true);
  for (const pickup of [{ ...GUIDE.pickup, pickup_zone_id: 'C' }, { ...GUIDE.pickup, bay_id: 'B-1' }]) {
    assert.equal(isGuideOf({ ...GUIDE, pickup }, ASSIGNMENT), false);
    assert.equal(isGuideOf({ ...GUIDE, pickup }, { ...ASSIGNMENT, pickup: null }), true);
  }
  assert.equal(isGuideOf({ ...GUIDE, vehicle: { ...GUIDE.vehicle, plate_number: '다른 차' } }, { ...ASSIGNMENT, pickup: null }), false);
});

test('앞선 조회가 오래 걸려도 정기 조회를 겹쳐 보내지 않는다', async (t) => {
  let now = 0;
  t.mock.method(performance, 'now', () => now);
  const { server, guide } = setup();
  let release = () => {};
  server.locate = () => new Promise((resolve) => (release = () => resolve(null)));
  const first = guide.load();
  now = 9000;
  const second = guide.refresh();
  release();
  await Promise.all([first, second]);
  assert.equal(server.paths.length, 1);
  server.locate = async () => null;
  await guide.refresh();
  assert.equal(server.paths.length, 2);
});
