import assert from 'node:assert/strict'
import { test } from 'node:test'
import { proposalOf, summaryOf } from '../src/api/call-display.ts'

test('공개 호출 상세에서 제안 목록이 없어도 인원과 운행을 표시한다', () => {
  const row = { headcount: 2, status: 'CONFIRMED', trip_id: 'T1' }
  assert.deepEqual(summaryOf(row), { people: 2, status: 'CONFIRMED', tripId: 'T1' })
  assert.equal(proposalOf(row), null)
})

test('확정 전이나 확정 후보가 여러 개이면 제안을 추측하지 않는다', () => {
  const p = { proposal_id: 'P1', proposal_status: 'CONFIRMED' }
  assert.equal(proposalOf({ proposals: [p, { ...p, proposal_id: 'P2' }] }), null)
  assert.equal(proposalOf({ proposal: { proposal_id: 'P1', status: 'HELD' } }), null)
  assert.equal(proposalOf({ proposals: [p] }), 'P1')
})
