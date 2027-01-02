import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createTracker } from './tracker.ts';

const settle = () => new Promise((resolve) => setImmediate(resolve));
const place = (timestamp = 1) => ({ coords: { latitude: 37.5, longitude: 127, accuracy: 5 }, timestamp });

function setup(permission = { granted: true, canAskAgain: true }) {
  const phone = { permission, answer: { granted: true, canAskAgain: true }, asks: 0, live: new Set<string>(), starts: 0, hold: null as Promise<void> | null };
  const send = { position: (_: ReturnType<typeof place>) => {}, heading: (_: { trueHeading: number; accuracy: number }) => {} };
  const watch = (name: 'position' | 'heading') => async (listen: never) => {
    await phone.hold;
    const key = `${name}${++phone.starts}`;
    phone.live.add(key);
    send[name] = listen;
    return { remove: () => void phone.live.delete(key) };
  };
  const tracker = createTracker({
    getPermission: async () => phone.permission,
    askPermission: async () => {
      phone.asks++;
      await phone.hold;
      return (phone.permission = phone.answer);
    },
    watchPosition: watch('position'), watchHeading: watch('heading'),
  });
  return { phone, send, tracker };
}

test('열면 위치와 방향을 하나씩만 받고, 닫으면 모두 멈춘다', async () => {
  const { phone, send, tracker } = setup();
  tracker.open();
  tracker.open();
  await settle();
  assert.equal(phone.live.size, 2);
  send.position(place());
  send.heading({ trueHeading: 90, accuracy: 3 });
  assert.deepEqual([tracker.get().found, tracker.get().heading], [place(), 90]);
  tracker.close();
  assert.deepEqual([phone.live.size, tracker.get().heading], [0, null]);
  send.position(place(2));
  send.heading({ trueHeading: 10, accuracy: 3 });
  assert.deepEqual([tracker.get().found, tracker.get().heading], [place(), null]);
  tracker.open();
  await settle();
  assert.equal(phone.live.size, 2);
});

test('권한이나 시작을 기다리는 사이에 떠나면 남지 않는다', async () => {
  for (const granted of [true, false]) {
    const { phone, tracker } = setup({ granted, canAskAgain: true });
    let release = () => {};
    phone.hold = new Promise((resolve) => (release = resolve));
    tracker.open();
    await settle();
    tracker.close();
    release();
    await settle();
    await settle();
    assert.equal(phone.live.size, 0);
  }
});

test('권한은 한 번만 묻고, 설정에서 허용하고 돌아오면 다시 받는다', async () => {
  const { phone, tracker } = setup({ granted: false, canAskAgain: true });
  phone.answer = { granted: false, canAskAgain: true };
  tracker.open();
  await settle();
  assert.deepEqual([phone.asks, tracker.get().isDenied, phone.live.size], [1, true, 0]);
  tracker.close();
  tracker.open();
  await settle();
  assert.deepEqual([phone.asks, tracker.get().isDenied], [1, true]);
  tracker.close();
  phone.permission = { granted: true, canAskAgain: true };
  tracker.open();
  await settle();
  assert.deepEqual([phone.asks, tracker.get().isDenied, phone.live.size], [1, false, 2]);
});

test('다시 물을 수 없으면 묻지 않는다', async () => {
  const { phone, tracker } = setup({ granted: false, canAskAgain: false });
  tracker.open();
  await settle();
  assert.deepEqual([phone.asks, tracker.get().isDenied], [0, true]);
});

test('방향은 5도 넘게 바뀔 때만 바꾸고, 모르게 되면 바로 비운다', async () => {
  const { send, tracker } = setup();
  tracker.open();
  await settle();
  const seen = [[358, 3], [3, 3], [3.5, 3], [7, 3], [10, 0], [10, 3]].map(([trueHeading, accuracy]) => {
    send.heading({ trueHeading, accuracy });
    return tracker.get().heading;
  });
  assert.deepEqual(seen, [358, 358, 3.5, 3.5, null, 10]);
});

test('나침반이 없어도 위치는 받는다', async () => {
  const { phone } = setup();
  let listen = (_: ReturnType<typeof place>) => {};
  const tracker = createTracker({ getPermission: async () => phone.permission, askPermission: async () => phone.permission, watchPosition: async (next) => ((listen = next), { remove() {} }), watchHeading: async () => { throw new Error('나침반 없음'); } });
  tracker.open();
  await settle();
  listen(place());
  assert.deepEqual([tracker.get().found, tracker.get().heading], [place(), null]);
});

test('위치 받기가 실패하면 설정 창 없이 다시 시도하고, 닫으면 그만둔다', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const granted = async () => ({ granted: true, canAskAgain: true });
  const prompts: boolean[] = [];
  let [failures, headings, live] = [1, 0, 0];
  const tracker = createTracker({
    getPermission: granted, askPermission: granted,
    watchPosition: async (_, canPrompt) => {
      prompts.push(canPrompt);
      if (failures-- > 0) throw new Error('위치 꺼짐');
      live++;
      return { remove: () => void live-- };
    },
    watchHeading: async () => (headings++, { remove() {} }),
  });
  tracker.open();
  await settle();
  assert.deepEqual([prompts, live], [[true], 0]);
  t.mock.timers.tick(5000);
  await settle();
  assert.deepEqual([prompts, live, headings], [[true, false], 1, 1]);
  tracker.close();
  assert.equal(live, 0);
  failures = 1;
  tracker.open();
  await settle();
  tracker.close();
  t.mock.timers.tick(5000);
  await settle();
  assert.deepEqual([prompts, live], [[true, false, false], 0]);
});
