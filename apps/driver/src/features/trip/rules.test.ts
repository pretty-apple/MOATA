import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  alightings, askedParty, canArrive, concerns, currentStop, dropoffs, dropState, follow, goalsOf, hasStayed, headcount, isDone, isNearPickup, isOutdated, lastAlightedAt, meterProblem, newer, nextGoal, nextParty, parties, people, pickupKey, stayNear, whoAsked, screenOf, viewOf, waitsForVia, type Stay, type Trip,
} from './rules.ts';
import { riding, trip } from './fixture.ts';

test('운행 상세만 보고 화면을 고른다', () => {
  assert.equal(screenOf(trip([['a', 'c1', 'WAITING', 2]], { boarding_deadline_at: null })), 'ARRIVE');
  for (const status of ['WAITING', 'CHECKED_IN', 'PIN_VERIFIED', 'RECHECK']) {
    assert.equal(screenOf(trip([['a', 'c1', 'BOARDED', 2], ['b', 'c1', status, 3]])), 'BOARD');
  }
  assert.equal(screenOf(trip([['a', 'c1', 'BOARDED', 2]])), 'DEPART');
  assert.equal(screenOf(riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3])), 'DROP');
  assert.equal(screenOf(riding(['a', 'c1', 'ALIGHTED', 2])), 'FINISH');
  for (const status of ['COMPLETED', 'INTERRUPTED', 'CANCELED'] as const) assert.equal(screenOf(trip([], { status, stops: [] })), 'ENDED');
});

test('전원 미탑승이면 출발할 수 없다', () => {
  assert.equal(screenOf(trip([])), 'EMPTY');
});

test('승차 지점과 하차지에 모두 나와도 한 사람은 한 번만 센다', () => {
  const now = trip([['a', 'c1', 'WAITING', 2], ['b', 'c1', 'WAITING', 3], ['c', 'c2', 'WAITING', 3]]);
  assert.deepEqual(people(now).map((p) => p.participant_id), ['a', 'b', 'c']);
  assert.deepEqual(parties(now).map(({ callId, order, members }) => [callId, order, members.length]), [['c1', 1, 2], ['c2', 2, 1]]);
});

test('단독은 신청 인원을, 동승은 명단의 인원을 보여 준다', () => {
  const solo = trip([['a', 'c1', 'BOARDED', 2]], { passenger_count: 3 });
  assert.deepEqual([headcount(solo, people(solo)), headcount(solo, parties(solo)[0].members), headcount(solo, [])], [3, 3, 0]);
  const shared = trip([['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 3], ['c', 'c2', 'WAITING', 3]]);
  assert.deepEqual([headcount(shared, people(shared)), ...parties(shared).map((one) => headcount(shared, one.members))], [3, 2, 1]);
});

test('지금 하차지는 타고 있는 승객이 있는 가장 앞 하차지다', () => {
  const now = riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 4], ['c', 'c2', 'BOARDED', 3]);
  assert.equal(currentStop(now)?.sequence, 3);
  assert.equal(currentStop({ ...now, stops: [...now.stops].reverse() })?.sequence, 3);
  assert.equal(currentStop(riding(['a', 'c1', 'ALIGHTED', 2])), undefined);
});

test('하차는 한 일행씩, 그곳에 내리는 탄 승객만 보낸다', () => {
  const before = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 3], ['c', 'c2', 'BOARDED', 2], ['d', 'c2', 'BOARDED', 2]);
  assert.deepEqual(nextParty(before)?.members.map((p) => p.participant_id), ['a']);
  const after = riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3], ['c', 'c2', 'BOARDED', 2], ['d', 'c2', 'BOARDED', 2]);
  assert.deepEqual([nextParty(after)?.callId, nextParty(after)?.members.map((p) => p.participant_id)], ['c2', ['c', 'd']]);
});

test('같은 곳에서 한 일행만 내렸으면 안내할 곳이 그대로다', () => {
  assert.equal(nextGoal(riding(['a', 'c1', 'BOARDED', 2], ['b', 'c2', 'BOARDED', 2], ['c', 'c2', 'BOARDED', 3])), 's2');
  assert.equal(nextGoal(riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c2', 'BOARDED', 2], ['c', 'c2', 'BOARDED', 3])), 's2');
  assert.equal(nextGoal(riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c2', 'ALIGHTED', 2], ['c', 'c2', 'BOARDED', 3])), 's3');
});

test('도착 전에는 승차 지점, 출발 확인부터는 첫 하차지로 안내하고 그 밖에는 안내하지 않는다', () => {
  assert.equal(nextGoal(trip([['a', 'c1', 'WAITING', 2]], { boarding_deadline_at: null })), 's1');
  assert.equal(nextGoal(trip([['a', 'c1', 'WAITING', 2]])), null);
  assert.equal(nextGoal(trip([['a', 'c1', 'BOARDED', 2]])), 's2');
  assert.equal(nextGoal(riding(['a', 'c1', 'ALIGHTED', 2])), null);
});

test('승객이 있는 하차지를 순서대로 보여 준다', () => {
  assert.deepEqual(dropoffs(trip([['a', 'c1', 'BOARDED', 4], ['b', 'c1', 'BOARDED', 2]])).map((s) => s.sequence), [2, 4]);
});

test('미터 금액은 비었거나 앞 금액보다 작으면 보내지 않는다', () => {
  assert.ok(meterProblem('', null));
  assert.ok(meterProblem('8999', 9000));
  assert.ok(meterProblem('2147483648', null));
  assert.equal(meterProblem('9000', 9000), '');
  assert.equal(meterProblem('12000', 9000), '');
  assert.equal(meterProblem('4800', null), '');
});

test('5초 안의 위치이고 오차가 50m 이하일 때만 도착할 수 있다', () => {
  const position = { lat: 37.5, lng: 127, heading: null, accuracy: 50, time: 100_000 };
  assert.equal(canArrive(position, 100_000), true);
  assert.equal(canArrive({ ...position, accuracy: 50.1 }, 100_000), false);
  assert.equal(canArrive(null, 100_000), false);
  assert.equal(canArrive({ ...position, time: 200_000 }, 100_000), false);
});

test('새 위치 없이 5초가 지나면 도착 버튼이 꺼진다', () => {
  const position = { lat: 37.5, lng: 127, heading: null, accuracy: 8, time: 100_000 };
  assert.equal(canArrive(position, 105_000), true);
  assert.equal(canArrive(position, 105_001), false);
});

test('이 운행의 알림만 고른다', () => {
  const now = trip([['a', 'c1', 'WAITING', 2]]);
  assert.equal(concerns({ type: 'driver.arrived', data: { trip_id: 't1' } }, now), true);
  assert.equal(concerns({ type: 'driver.arrived', data: { trip_id: 't2', call_id: 'c1' } }, now), false);
  assert.equal(concerns({ type: 'boarding.updated', data: { call_id: 'c1' } }, now), true);
  assert.equal(concerns({ type: 'boarding.updated', data: { call_id: 'c9' } }, now), false);
  assert.equal(concerns({ type: 'notification', data: null }, now), false);
});

test('늦게 온 옛 응답은 버린다', () => {
  const [old, now] = [trip([], { state_version: 4 }), trip([], { state_version: 5 })];
  assert.equal(newer(null, old), old);
  assert.equal(newer(now, old), now);
  const same = trip([], { state_version: 5 });
  assert.equal(newer(now, same), same);
});

test('저장이 실패해도 다시 읽은 상세에 이미 처리돼 있으면 이어 간다', () => {
  const waiting = trip([['a', 'c1', 'BOARDED', 2]], { boarding_deadline_at: null });
  const ready = trip([['a', 'c1', 'BOARDED', 2]]);
  const on = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c1', 'BOARDED', 3]);
  const off = riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3]);
  assert.deepEqual([isDone({ type: 'arrive' }, waiting), isDone({ type: 'arrive' }, ready)], [false, true]);
  assert.deepEqual([isDone({ type: 'start' }, ready), isDone({ type: 'start' }, on)], [false, true]);
  assert.deepEqual([isDone({ type: 'alight', ids: ['a'] }, on), isDone({ type: 'alight', ids: ['a'] }, off)], [false, true]);
  assert.deepEqual([isDone({ type: 'complete' }, off), isDone({ type: 'complete' }, trip([], { status: 'COMPLETED' }))], [false, true]);
  for (const type of ['arrive', 'start'] as const) assert.equal(isDone({ type }, trip([], { status: 'CANCELED', boarding_deadline_at: null })), false);
  assert.equal(isDone({ type: 'alight', ids: ['a'] }, trip([], { status: 'CANCELED' })), false);
});

test('실시간 연결이 다시 되면 운행을 다시 읽는다', () => {
  assert.equal(concerns({ type: 'auth.ok', data: { connection_id: 'conn_1' } }, trip([['a', 'c1', 'WAITING', 2]])), true);
});

test('하차 저장 직후 끊겨 옛 상세가 남아도 다시 읽으면 다음 하차지로 넘어간다', () => {
  const before = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c2', 'BOARDED', 3]);
  const after = riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c2', 'BOARDED', 3]);
  assert.equal(concerns({ type: 'auth.ok', data: {} }, before), true);
  const now = newer(before, after);
  assert.deepEqual([nextGoal(now), nextParty(now)?.callId, isDone({ type: 'alight', ids: ['a'] }, now)], ['s3', 'c2', true]);
});

test('남은 목적지는 도착 전에는 승차 지점부터, 그 뒤에는 내릴 승객이 있는 곳만이다', () => {
  const riders: Rider[] = [['a', 'c1', 'WAITING', 2], ['b', 'c2', 'WAITING', 3]];
  assert.deepEqual(goalsOf(trip(riders, { boarding_deadline_at: null })), ['s1', 's2', 's3']);
  assert.deepEqual(goalsOf(trip(riders)), []);
  assert.deepEqual(goalsOf(trip([['a', 'c1', 'BOARDED', 2], ['b', 'c2', 'BOARDED', 4]])), ['s2', 's4']);
  assert.deepEqual(goalsOf(riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c2', 'BOARDED', 4])), ['s4']);
  assert.deepEqual(goalsOf(riding(['a', 'c1', 'ALIGHTED', 2])), []);
});

test('하차지나 승객 정보가 비어 있어도 멈추거나 끝난 운행으로 보지 않는다', () => {
  const noStops = (now: Trip) => ({ ...now, stops: now.stops.filter((s) => s.kind === 'PICKUP') });
  const ready = noStops(trip([['a', 'c1', 'BOARDED', 2]]));
  assert.deepEqual([screenOf(ready), dropoffs(ready), nextGoal(ready), goalsOf(ready)], ['DEPART', [], null, []]);
  const on = noStops(riding(['a', 'c1', 'BOARDED', 2]));
  assert.deepEqual([screenOf(on), nextGoal(on), nextParty(on), goalsOf(on)], ['MISSING', null, undefined, []]);
  const nobody = riding();
  assert.deepEqual([screenOf(nobody), lastAlightedAt(nobody)], ['FINISH', null]);
  assert.equal(lastAlightedAt(riding(['a', 'c1', 'ALIGHTED', 2])), null);
});

test('중단 화면은 타고 있는 승객이 있을 때만 열려 있다', () => {
  assert.equal(viewOf(riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'BOARDED', 3]), true), 'INTERRUPT');
  assert.equal(viewOf(riding(['a', 'c1', 'BOARDED', 2]), false), 'DROP');
  assert.equal(viewOf(riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c1', 'ALIGHTED', 3]), true), 'FINISH');
  for (const status of ['COMPLETED', 'INTERRUPTED', 'CANCELED'] as const) assert.equal(viewOf(trip([], { status, stops: [] }), true), 'ENDED');
});

test('중단 응답이 끊겨도 운행이 중단돼 있으면 처리된 것이다', () => {
  assert.equal(isDone({ type: 'interrupt' }, trip([], { status: 'INTERRUPTED', stops: [] })), true);
  assert.equal(isDone({ type: 'interrupt' }, riding(['a', 'c1', 'BOARDED', 2])), false);
  assert.equal(isDone({ type: 'interrupt' }, trip([], { status: 'COMPLETED', stops: [] })), false);
});

test('같은 일행이 같은 곳에서 따로 내리면 내린 시각별로 보여 준다', () => {
  const now = riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c2', 'ALIGHTED', 2], ['c', 'c2', 'ALIGHTED', 2], ['d', 'c2', 'ALIGHTED', 2]);
  const times = ['10:03', '10:01', '10:02', '10:01'];
  now.stops[1].passengers.forEach((p, i) => { p.alighted_at = `2026-12-29T${times[i]}:00Z`; });
  assert.deepEqual(alightings(now).map(({ stop, members, at }) => [stop.sequence, members.map((m) => m.participant_id).join(''), at?.slice(11, 16)]), [[2, 'bd', '10:01'], [2, 'c', '10:02'], [2, 'a', '10:03']]);
});

test('운행 중에 아직 지나지 않은 경유지만 기다린다', () => {
  const via = (is_passed: boolean) => ({ name: '잠실역', lat: 37.5, lng: 127, is_passed });
  const now = riding(['a', 'c1', 'BOARDED', 2]);
  assert.equal(waitsForVia({ ...now, via: via(false) }), true);
  for (const one of [now, { ...now, via: null }, { ...now, via: via(true) }, { ...now, status: 'ASSIGNED' as const, via: via(false) }]) assert.equal(waitsForVia(one), false);
  assert.deepEqual([via(true), via(false), null].map((one) => isDone({ type: 'via' }, { ...now, via: one })), [true, false, false]);
});

test('경유지를 지나기 전에 읽은 상세가 늦게 와도 되돌리지 않는다', () => {
  const at = (is_passed: boolean, state_version = 5) => ({ ...riding(['a', 'c1', 'BOARDED', 2]), state_version, via: { name: '잠실역', lat: 37.5, lng: 127, is_passed } });
  const [before, passed, later] = [at(false), at(true), at(true, 6)];
  assert.equal(newer(passed, before), passed);
  assert.equal(newer(before, passed), passed);
  assert.equal(newer(passed, later), later);
});

const placed = (now: Trip, stopId: string, more: object): Trip => ({ ...now, stops: now.stops.map((s) => (s.stop_id === stopId ? { ...s, ...more } : s)) });

test('같은 하차지의 이름이나 좌표가 바뀔 때마다 바뀐 횟수를 센다', () => {
  const first = riding(['a', 'c1', 'BOARDED', 2]);
  assert.equal(follow(null, first), first);
  assert.equal(follow(first, { ...first }).moved, undefined);
  for (const more of [{ name: '강남역' }, { lat: 37.51 }, { lng: 127.01 }]) {
    assert.deepEqual(follow(first, placed(first, 's2', more)).moved, { count: 1, name: ({ name: '곳2', ...more }).name });
  }
  const second = follow(first, placed(first, 's2', { name: '강남역' }));
  assert.deepEqual(follow(second, { ...first, state_version: 6 }).moved, { count: 2, name: '곳2' });
  assert.deepEqual(follow(second, placed(first, 's2', { name: '강남역' })).moved, second.moved);
  assert.equal(follow(second, { ...first, state_version: 4 }), second);
});

test('다음 하차지, 동승의 여러 정차, 경유지 통과, 승차장 변경은 목적지 변경이 아니다', () => {
  const both = riding(['a', 'c1', 'BOARDED', 2], ['b', 'c2', 'BOARDED', 3]);
  const via = { name: '경유', lat: 37.5, lng: 127, is_passed: false };
  const cases: [Trip, Trip][] = [
    [both, riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c2', 'BOARDED', 3])],
    [both, riding(['b', 'c2', 'BOARDED', 3])],
    [riding(['a', 'c1', 'BOARDED', 2]), both],
    [{ ...both, via }, { ...both, via: { ...via, is_passed: true } }],
    [both, placed(riding(['a', 'c1', 'ALIGHTED', 2], ['b', 'c2', 'BOARDED', 3]), 's2', { name: '지난 곳' })],
    [both, placed(both, 's1', { name: '새 승차장', lat: 37.6 })],
  ];
  for (const [old, next] of cases) assert.equal(follow(old, next).moved, undefined);
  const waiting = trip([['a', 'c1', 'WAITING', 2]], { boarding_deadline_at: null });
  assert.equal(follow(waiting, placed(waiting, 's1', { name: '새 승차장', lat: 37.6 })).moved, undefined);
});

test('바뀐 목적지를 확인하는 동안에도 안내할 곳은 그대로라 화면이 꺼지지 않는다', () => {
  const now = riding(['a', 'c1', 'BOARDED', 2]);
  assert.deepEqual([isOutdated(now, 5), isOutdated(now, 6), isOutdated({ ...now, status: 'COMPLETED' }, 6)], [false, true, false]);
  assert.equal(nextGoal({ ...now, outdated: true }), 's2');
});

test('승차장이 바뀌었을 때만 앞의 안내를 버린다', () => {
  const waiting = trip([['a', 'c1', 'WAITING', 2]], { boarding_deadline_at: null });
  assert.equal(pickupKey(waiting), pickupKey({ ...waiting, state_version: 9 }));
  assert.equal(pickupKey(waiting), pickupKey(placed(waiting, 's2', { name: '새 하차지', lat: 37.6 })));
  assert.notEqual(pickupKey(waiting), pickupKey(placed(waiting, 's1', { name: '새 승차장', lat: 37.6 })));
  assert.equal(pickupKey({ ...waiting, stops: [] }), '');
});

test('승차장 100m 안에서 정확한 새 위치일 때만 도착을 물어본다', () => {
  const now = trip([['a', 'c1', 'WAITING', 2]], { boarding_deadline_at: null });
  const pickup = now.stops.find((s) => s.kind === 'PICKUP')!;
  const at = (north: number, accuracy = 5, time = 1000) => ({ lat: pickup.lat + north / 111_195, lng: pickup.lng, accuracy, heading: null, time });
  assert.equal(isNearPickup(now, at(90), 1000), true);
  assert.equal(isNearPickup(now, at(110), 1000), false);
  assert.equal(isNearPickup(now, at(0, 60), 1000), false);
  assert.equal(isNearPickup(now, at(0), 10_000), false);
  assert.equal(isNearPickup(now, null, 1000), false);
});

test('하차지 100m 안이거나 위치가 10초 넘게 없을 때만 하차 버튼을 켠다', () => {
  const stop = { lat: 37.5, lng: 127.08 };
  const at = (north: number, accuracy = 5, time = 20_000) => ({ lat: stop.lat + north / 111_195, lng: stop.lng, accuracy, heading: null, time });
  const check = (position: ReturnType<typeof at> | null, seenAt = 20_000) => dropState(stop, position, seenAt, 20_000);
  assert.deepEqual([check(at(90)), check(at(110)), check(at(3000), 0)], ['NEAR', 'FAR', 'FAR']);
  assert.deepEqual([check(null), check(null, 10_001), check(null, 10_000)], ['FAR', 'FAR', 'LOST']);
  assert.deepEqual([check(at(0, 60)), check(at(0, 60), 0), check(at(0, 5, 1000), 0)], ['FAR', 'LOST', 'LOST']);
});

test('승차장 근처에서 5초 멈춰야 도착으로 보고, 지나가는 차는 거른다', () => {
  const now = trip([['a', 'c1', 'WAITING', 2]], { boarding_deadline_at: null });
  const pickup = now.stops.find((s) => s.kind === 'PICKUP')!;
  const at = (north: number, time: number) => ({ lat: pickup.lat + north / 111_195, lng: pickup.lng, accuracy: 5, heading: null, time });
  const run = (places: [north: number, time: number][]) => {
    let stay: Stay = null;
    return places.map(([north, time]) => {
      const position = at(north, time);
      stay = stayNear(stay, now, position, time);
      return hasStayed(stay, position);
    });
  };
  assert.deepEqual(run([[80, 0], [78, 2500], [84, 5000]]), [false, false, true]);
  assert.deepEqual(run([[90, 0], [50, 3000], [10, 6000], [-30, 9000], [-70, 12_000]]), [false, false, false, false, false]);
  assert.deepEqual(run([[95, 0], [105, 3000], [95, 5000], [95, 9000], [95, 10_000]]), [false, false, false, false, true]);
  assert.deepEqual(run([[80, 0], [80, 30_000], [80, 33_000], [80, 35_000]]), [false, false, false, true]);
});

test('일행을 차례로 묻고, 미탑승으로 답한 일행은 마감 뒤에 한 번 더 묻는다', () => {
  const now = trip([['a', 'c1', 'WAITING', 2], ['b', 'c1', 'BOARDED', 2], ['c', 'c2', 'CHECKED_IN', 3]]);
  const ask = (chosen: string | null, absent: string[], late = false) => askedParty(now, { chosen, absent }, late)?.callId;
  assert.equal(ask(null, []), 'c1');
  assert.equal(ask(null, ['c1']), 'c2');
  assert.equal(ask(null, ['c1', 'c2']), undefined);
  assert.equal(ask('c1', ['c1', 'c2']), 'c1');
  assert.equal(ask(null, ['c1', 'c2'], true), 'c1');
  assert.equal(ask(null, ['c1', 'c2', 'c1/late', 'c2/late'], true), undefined);
  assert.equal(askedParty(trip([['a', 'c1', 'BOARDED', 2]]), { chosen: 'c1', absent: [] }, false), undefined);
  assert.equal(whoAsked(now, parties(now)[0]), 'a* 님 일행이');
  assert.equal(whoAsked(now, parties(now)[1]), 'c* 님이');
});

test('탑승과 노쇼는 저장됐는지 명단으로 확인한다', () => {
  const now = trip([['a', 'c1', 'BOARDED', 2], ['b', 'c2', 'WAITING', 2]]);
  assert.equal(isDone({ type: 'board', ids: ['a'] }, now), true);
  assert.equal(isDone({ type: 'board', ids: ['b'] }, now), false);
  assert.equal(isDone({ type: 'no-show', ids: ['b'] }, now), false);
  assert.equal(isDone({ type: 'no-show', ids: ['x'] }, now), true);
});

test('취소된 운행은 정차지가 남아 있어도 안내할 곳이 없어 길 안내와 음성이 멈춘다', () => {
  const before = trip([['a', 'c1', 'WAITING', 2]], { boarding_deadline_at: null });
  const canceled = { ...before, status: 'CANCELED' as const };
  assert.deepEqual([nextGoal(before), goalsOf(before).length > 0], ['s1', true]);
  assert.deepEqual([nextGoal(canceled), goalsOf(canceled)], [null, []]);
});
