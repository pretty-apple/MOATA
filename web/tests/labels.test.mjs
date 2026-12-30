import assert from 'node:assert/strict'
import test from 'node:test'
import { eventTone, tone } from '../src/labels.ts'

test('취소와 실패만 빨간 배지로 보인다', () => {
  for (const code of ['CANCELED', 'FAILED', 'REJECTED', 'SUSPENDED', 'NO_SHOW', 'URGENT', 'PERMISSION_DENIED']) assert.equal(tone(code), 'bad', code)
})

test('끝났거나 진행 중인 상태는 보라 배지로 보인다', () => {
  for (const code of ['ACTIVE', 'APPROVED', 'CONFIRMED', 'COMPLETED', 'PROCESSING', 'REFUNDED', 'SUCCEEDED']) assert.equal(tone(code), 'primary', code)
})

test('기다리는 상태와 모르는 코드는 회색 배지로 보인다', () => {
  for (const code of ['PENDING', 'REQUESTED', 'UNMATCHED', 'QUEUED', 'SOMETHING_NEW', null, undefined]) assert.equal(tone(code), 'plain', String(code))
})

test('이력은 사유가 거절·취소·실패여도 빨간 점으로, 모르는 코드는 회색 점으로 보인다', () => {
  for (const [kind, reason] of [['DRIVER_REQUEST_CLOSED', 'DECLINED'], ['DRIVER_REQUEST_CLOSED', 'TIMEOUT'], ['CLOSED', 'NO_DRIVER'], ['CLOSED', 'REP_REJECTED'], ['PARTY_CANCELED', null], ['DRIVER_CANCEL_REASON', null], ['CANCELED', null]])
    assert.equal(eventTone(kind, reason), 'bad', `${kind} ${reason}`)
  assert.equal(eventTone('DRIVER_ACCEPTED', null), 'primary')
  assert.equal(eventTone('SOMETHING_NEW', null), 'plain')
})
