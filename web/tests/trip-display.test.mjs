import assert from 'node:assert/strict'
import { test } from 'node:test'
import { decisionText, poolOf, sharedTime, timelineOf } from '../src/api/trip-display.ts'
import { label, passenger } from '../src/labels.ts'

const at = (minute) => `2026-12-27T13:${String(minute).padStart(2, '0')}:00Z`
const rider = (status, boarded, alighted) => ({ participant_id: `ptc_${status}`, status, boarded_at: boarded ?? null, alighted_at: alighted ?? null })
const party = (id, ...passengers) => ({ trip_party_id: id, call_id: `call_${id}`, representative_customer_id: null, order_id: null, passengers })
const rowsOf = (parties, status = 'COMPLETED') => timelineOf(parties, status).parties.flatMap((p) => p.passengers)

test('승객을 같은 시간축에 놓고 일행을 글자로 나눈다', () => {
  const line = timelineOf([party('1', rider('ALIGHTED', at(10), at(20)), rider('ALIGHTED', at(10), at(30))), party('2', rider('ALIGHTED', at(15), at(50)))], 'COMPLETED')
  assert.deepEqual([line.start, line.end], [at(10), at(50)])
  assert.deepEqual(line.parties.map((p) => p.letter), ['A', 'B'])
  assert.deepEqual(line.parties.flatMap((p) => p.passengers).map((r) => [r.name, r.bar, r.end]), [
    ['승객 1', { left: 0, width: 25 }, '하차'], ['승객 2', { left: 0, width: 50 }, '하차'], ['승객 3', { left: 12.5, width: 87.5 }, '하차'],
  ])
})

test('시각 글자의 소수 자리가 달라도 실제 시각으로 비교한다', () => {
  const line = timelineOf([party('1', rider('ALIGHTED', '2026-12-27T13:10:00.500Z', at(20)), rider('ALIGHTED', at(10), at(20)))], 'COMPLETED')
  assert.equal(line.start, at(10))
})

test('탑승 시각이 없으면 막대 없이 상태를 보여 준다', () => {
  const rows = rowsOf([party('1', rider('NO_SHOW'), rider('WAITING'), rider('ALIGHTED', null, at(20)), rider('RECHECK'))], 'IN_PROGRESS')
  assert.deepEqual(rows.map((r) => [r.bar, r.end]), [[null, '미탑승'], [null, '승차 대기'], [null, '하차'], [null, '탑승 재확인']])
})

test('미탑승 승객은 탑승 시각이 남아 있어도 막대를 그리지 않는다', () => {
  const line = timelineOf([party('1', rider('NO_SHOW', at(1)), rider('ALIGHTED', at(10), at(20)))], 'COMPLETED')
  assert.deepEqual(line.parties[0].passengers.map((r) => [r.bar, r.end]), [[null, '미탑승'], [{ left: 0, width: 100 }, '하차']])
  assert.equal(line.start, at(10))
})

test('하차 시각이 없으면 지어내지 않고 운행 상태에 맞게 알린다', () => {
  const parties = [party('1', rider('BOARDED', at(10)), rider('ALIGHTED', at(10), at(20)))]
  for (const [status, end] of [['ASSIGNED', '탑승 중'], ['IN_PROGRESS', '탑승 중'], ['COMPLETED', '하차 기록 없음'], ['INTERRUPTED', '하차 기록 없음'], ['CANCELED', '하차 기록 없음']]) {
    const [row] = rowsOf(parties, status)
    assert.deepEqual([row.bar, row.end], [{ left: 0, width: null }, end])
  }
  assert.equal(rowsOf([party('1', rider('ALIGHTED', at(10)))], 'IN_PROGRESS')[0].end, '하차 기록 없음')
})

test('한 명뿐이거나 시각이 모두 같아도 막대 위치가 숫자다', () => {
  assert.deepEqual(rowsOf([party('1', rider('ALIGHTED', at(10), at(20)))])[0].bar, { left: 0, width: 100 })
  assert.deepEqual(rowsOf([party('1', rider('BOARDED', at(10)))], 'IN_PROGRESS')[0].bar, { left: 0, width: null })
  const same = [party('1', rider('ALIGHTED', at(10), at(10))), party('2', rider('ALIGHTED', at(10), at(10)))]
  assert.deepEqual(rowsOf(same).map((r) => r.bar), [{ left: 0, width: 0 }, { left: 0, width: 0 }])
})

test('하차가 탑승보다 이르면 막대를 그리지 않고 확인이 필요하다고 알린다', () => {
  const [row] = rowsOf([party('1', rider('ALIGHTED', at(20), at(10)))])
  assert.deepEqual([row.bar, row.end], [null, '시각 확인 필요'])
})

test('탄 사람이 없거나 일행이 비어도 시간축 없이 그대로 준다', () => {
  assert.deepEqual(timelineOf([], 'CANCELED'), { start: null, end: null, parties: [] })
  const empty = timelineOf([party('1')], 'CANCELED')
  assert.deepEqual([empty.start, empty.parties[0].passengers], [null, []])
})

test('함께 탄 시간은 서버 값만 쓰고 null을 0분으로 적지 않는다', () => {
  assert.deepEqual([null, 0, 45, 60, 90, 1560, 3600, 3725].map(sharedTime), ['확인되지 않음', '1초 미만', '45초', '1분', '1분 30초', '26분', '1시간', '1시간 2분 5초'])
})

test('응답이 없는 대표는 합승이 끝났는지에 따라 다르게 적는다', () => {
  assert.deepEqual(['PROPOSED', 'MATCHED', 'COMPLETED', 'CLOSED'].map((status) => decisionText(null, status)), ['응답 전', '응답 전', '응답 없음', '응답 없음'])
  assert.deepEqual([decisionText('ACCEPTED', 'CLOSED'), decisionText('DECLINED', 'PROPOSED')], ['수락', '거절'])
})

test('같은 운행의 합승만 고른다', () => {
  const pools = [{ pool_id: 'pool_1', trip_id: 'trip_2' }, { pool_id: 'pool_2', trip_id: null }, { pool_id: 'pool_3', trip_id: 'trip_1' }]
  assert.equal(poolOf(pools, 'trip_1'), 'pool_3')
  assert.equal(poolOf(pools, 'trip_9'), null)
})

test('승객의 RECHECK는 결제의 RECHECK와 이름이 다르다', () => {
  assert.equal(label('RECHECK'), '결과 재확인')
  assert.equal(passenger('RECHECK'), '탑승 재확인')
  for (const code of ['MATCHED', 'PROPOSED', 'POOL']) assert.notEqual(label(code), code)
  for (const code of ['WAITING', 'CHECKED_IN', 'PIN_VERIFIED', 'BOARDED', 'ALIGHTED', 'NO_SHOW']) assert.notEqual(passenger(code), code)
})
