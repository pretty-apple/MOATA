// 실행: cd web && node --test tests/customers.test.mjs  (.ts를 그대로 읽는 Node 22.18 이상)
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { customerPath, koreanPeriod, pagePath, start } from '../src/api/customers.ts'

const KEY = 'moata-admin-token'
let saved, asked, expired

const define = (name, value) => Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })

beforeEach(() => {
  saved = new Map([[KEY, 'token-1']])
  asked = []
  expired = 0
  define('sessionStorage', {
    getItem: (key) => saved.get(key) ?? null,
    setItem: (key, value) => saved.set(key, value),
    removeItem: (key) => saved.delete(key),
  })
  define('window', new EventTarget())
  window.addEventListener('moata-expired', () => {
    expired += 1
    saved.delete(KEY) // App의 leave가 하는 일
  })
  // 응답은 answer를 부를 때까지 오지 않는다
  define('fetch', (url, options) => new Promise((resolve, reject) => {
    asked.push({
      url, options, reject,
      answer: (status, data, message = '') => resolve(new Response(JSON.stringify({ status_code: status, data, message, error: null }), { status })),
    })
  }))
})

const settle = () => new Promise((resolve) => setTimeout(resolve, 5))

function open(id, isExpected) {
  const results = []
  return { results, stop: start(customerPath(id), (result) => results.push(result), isExpected) }
}

test('주소에 고객 ID와 쪽을 넣는다', () => {
  assert.equal(customerPath('mem_1/../x?'), '/customers/mem_1%2F..%2Fx%3F')
  assert.equal(pagePath('/customers', '', 1), '/customers?page=1')
  assert.equal(pagePath('/customers', 'phone_last4=1234', 2), '/customers?phone_last4=1234&page=2')
})

test('브라우저 시간대와 상관없이 한국 자정을 UTC로 보내고 끝 날짜를 포함한다', () => {
  const before = process.env.TZ
  try {
    for (const [zone, offset] of [['Asia/Seoul', -540], ['UTC', 0], ['America/Los_Angeles', 480], ['Pacific/Kiritimati', -840]]) {
      process.env.TZ = zone
      assert.equal(new Date('2026-12-24T00:00:00Z').getTimezoneOffset(), offset, zone) // 시간대가 실제로 바뀌었다
      const sent = Object.fromEntries(new URLSearchParams(koreanPeriod('relation=SUBJECT&from_day=2026-12-24&to_day=2026-12-24')))
      assert.deepEqual(sent, { relation: 'SUBJECT', from: '2026-12-23T15:00:00Z', to: '2026-12-24T15:00:00Z' }, zone)
    }
  } finally {
    if (before === undefined) delete process.env.TZ
    else process.env.TZ = before
  }
})

test('고르지 않은 날짜는 보내지 않고 해를 넘기는 끝 날짜도 다음 날로 바꾼다', () => {
  assert.equal(koreanPeriod(''), '')
  assert.equal(koreanPeriod('relation=REPORTER'), 'relation=REPORTER')
  assert.equal(new URLSearchParams(koreanPeriod('from_day=2027-01-01')).get('from'), '2026-12-31T15:00:00Z')
  assert.deepEqual([...new URLSearchParams(koreanPeriod('to_day=2026-12-31'))], [['to', '2026-12-31T15:00:00Z']])
})

test('조회한 결과를 한 번 준다', async () => {
  const a = open('A')
  assert.equal(asked[0].url, '/api/v1/admin/customers/A')
  assert.equal(asked[0].options.headers.Authorization, 'Bearer token-1')
  asked[0].answer(200, { customer_id: 'A' })
  await settle()
  assert.deepEqual(a.results, [{ data: { customer_id: 'A' } }])
})

test('A→B→A에서 처음 A의 늦은 성공과 B의 늦은 실패를 버린다', async () => {
  const first = open('A')
  first.stop()
  const second = open('B')
  second.stop()
  const third = open('A')
  asked[2].answer(200, { customer_id: 'A', turn: 3 })
  await settle()
  asked[0].answer(200, { customer_id: 'A', turn: 1 })
  asked[1].answer(500, null, '서버 오류가 발생했습니다.')
  await settle()
  assert.deepEqual([first.results, second.results, third.results], [[], [], [{ data: { customer_id: 'A', turn: 3 } }]])
})

test('같은 조건으로 다시 시도하면 앞선 요청의 실패를 버린다', async () => {
  const first = open('A')
  first.stop()
  const again = open('A')
  asked[0].reject(new TypeError('network'))
  await settle()
  asked[1].answer(200, { customer_id: 'A' })
  await settle()
  assert.deepEqual([first.results, again.results.length], [[], 1])
})

test('멈춘 요청의 늦은 403은 지금 화면을 닫지 않는다', async () => {
  const old = open('A')
  old.stop()
  asked[0].answer(403, null, '이 작업을 할 권한이 없습니다.')
  await settle()
  assert.deepEqual(old.results, [])
})

test('HTTP 상태를 그대로 주어 문구로 판단하지 않게 한다', async () => {
  for (const [status, message] of [[400, '유효하지 않은 요청입니다.'], [403, '이 작업을 할 권한이 없습니다.'], [404, '고객을 찾을 수 없습니다.'], [500, '서버 오류가 발생했습니다.']]) {
    const a = open('A')
    asked.at(-1).answer(status, null, message)
    await settle()
    assert.deepEqual(a.results, [{ failure: { status, message } }])
  }
  assert.equal(expired, 0)
})

test('연결이 끊기면 상태 0으로 알린다', async () => {
  const a = open('A')
  asked[0].reject(new TypeError('network'))
  await settle()
  assert.equal(a.results[0].failure.status, 0)
})

test('지금 세션의 401은 로그아웃만 시키고 화면에 다시 쓰지 않는다', async () => {
  const a = open('A')
  asked[0].answer(401, null, '인증 정보가 유효하지 않습니다.')
  await settle()
  assert.deepEqual([expired, a.results], [1, []])
})

test('이전 세션의 늦은 401·403·성공은 새 로그인에 영향을 주지 않는다', async () => {
  const old = [open('A'), open('A'), open('A')]
  saved.set(KEY, 'token-2')
  asked[0].answer(401, null)
  asked[1].answer(403, null)
  asked[2].answer(200, { customer_id: 'A' })
  await settle()
  assert.deepEqual([expired, saved.get(KEY), old.map((o) => o.results)], [0, 'token-2', [[], [], []]])
})

test('로그아웃한 뒤에 온 응답을 버린다', async () => {
  const a = open('A')
  saved.delete(KEY)
  asked[0].answer(200, { customer_id: 'A' })
  await settle()
  assert.deepEqual(a.results, [])
})

test('다른 고객의 응답은 표시하지 않는다', async () => {
  const a = open('A', (data) => data.customer_id === 'A')
  asked[0].answer(200, { customer_id: 'B', display_name: '다른 고객' })
  await settle()
  assert.equal(a.results[0].data, undefined)
  assert.ok(!JSON.stringify(a.results).includes('다른 고객"'))
})

test('고객 자료를 저장소에 남기지 않는다', async () => {
  open('A')
  asked[0].answer(200, { customer_id: 'A', display_name: '김윤서' })
  await settle()
  assert.deepEqual([...saved], [[KEY, 'token-1']])
})
