// 실행: node --test tests/cases.test.mjs (Node 24, web 폴더)
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'

const store = new Map([['moata-admin-token', 'token-1']])
globalThis.sessionStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: (k) => store.delete(k) }
globalThis.window = new EventTarget()

const { accessOf, actionsFor, casePath, createLatest, createSender, isStale, messageOf, nextLoading, nextSearch, readCase } = await import('../src/api/cases.ts')
const { ApiError } = await import('../src/api/client.ts')

let calls
let answer

const reply = (status, data, message = '메시지') => new Response(JSON.stringify({ data, message }), { status })

function deferred() {
  let resolve
  let reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function counter() {
  let n = 0
  return () => `key-${++n}`
}

beforeEach(() => {
  calls = []
  answer = () => reply(200, { saved: true })
  globalThis.fetch = async (url, init) => {
    calls.push({ url, method: init.method, key: init.headers['Idempotency-Key'], token: init.headers.Authorization, body: init.body && JSON.parse(init.body) })
    return answer(url, init)
  }
})

const keys = () => calls.map((call) => call.key)

test('POST에 토큰과 키를 붙여 한 번 보낸다', async () => {
  const sender = createSender(counter())
  assert.deepEqual(await sender.send('/cases', { original: '문의' }), { saved: true })
  assert.deepEqual(calls, [{ url: '/api/v1/admin/cases', method: 'POST', key: 'key-1', token: 'Bearer token-1', body: { original: '문의' } }])
})

test('기본 키는 UUID다', async () => {
  await createSender().send('/cases', {})
  assert.match(calls[0].key, /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/)
})

test('응답을 기다리는 동안 다시 눌러도 한 번만 보낸다', async () => {
  const gate = deferred()
  answer = () => gate.promise
  const sender = createSender(counter())
  const first = sender.send('/cases', { a: 1 })
  assert.equal(sender.isBusy(), true)
  assert.equal(await sender.send('/cases', { a: 1 }), undefined)
  assert.equal(await sender.send('/cases', { a: 2 }), undefined)
  assert.equal(sender.isBusy(), true)
  gate.resolve(reply(201, { case_id: 'case_1' }))
  assert.deepEqual(await first, { case_id: 'case_1' })
  assert.equal(sender.isBusy(), false)
  assert.equal(calls.length, 1)
})

test('연결 실패와 서버 오류 뒤 같은 내용은 같은 키로 다시 보낸다', async () => {
  const sender = createSender(counter())
  answer = () => { throw new TypeError('network') }
  await assert.rejects(sender.send('/cases', { a: 1 }), (e) => e instanceof ApiError && e.status === 0)
  assert.equal(sender.isBusy(), false)
  answer = () => reply(500, null)
  await assert.rejects(sender.send('/cases', { a: 1 }), (e) => e.status === 500)
  answer = () => reply(201, { saved: true })
  await sender.send('/cases', { a: 1 })
  assert.deepEqual(keys(), ['key-1', 'key-1', 'key-1'])
})

test('내용이나 주소가 다르면 새 키를 쓰고, 처음 내용으로 돌아오면 처음 키를 쓴다', async () => {
  const sender = createSender(counter())
  answer = () => reply(500, null)
  for (const [path, body] of [['/a', { v: 1 }], ['/a', { v: 2 }], ['/b', { v: 1 }], ['/a', { v: 1 }]]) await assert.rejects(sender.send(path, body))
  assert.deepEqual(keys(), ['key-1', 'key-2', 'key-3', 'key-1'])
})

test('성공한 뒤 같은 내용은 새 요청이다', async () => {
  const sender = createSender(counter())
  await sender.send('/cases/case_1/notes', { note: '확인' })
  await sender.send('/cases/case_1/notes', { note: '확인' })
  assert.deepEqual(keys(), ['key-1', 'key-2'])
})

test('다른 내용이 성공해도 결과를 모르는 요청의 키는 남고, 그 요청이 성공하면 새 키를 쓴다', async () => {
  const sender = createSender(counter())
  const [a, b] = [{ note: 'A' }, { note: 'B' }]
  answer = () => { throw new TypeError('network') }
  await assert.rejects(sender.send('/cases/case_1/notes', a), { status: 0 })
  answer = () => reply(201, { saved: true })
  for (const body of [b, a, a]) await sender.send('/cases/case_1/notes', body)
  assert.deepEqual(calls.map((call) => [call.body.note, call.key]), [['A', 'key-1'], ['B', 'key-2'], ['A', 'key-1'], ['A', 'key-3']])
})

test('처음부터 거절된 내용은 잊고, 결과를 몰랐던 내용은 거절된 뒤에도 키를 지킨다', async () => {
  const sender = createSender(counter())
  for (const [status, body] of [[422, { v: 1 }], [500, { v: 1 }], [403, { v: 1 }], [201, { v: 1 }]]) {
    answer = () => reply(status, { saved: true })
    await sender.send('/a', body).catch((e) => assert.equal(e.status, status))
  }
  assert.deepEqual(keys(), ['key-1', 'key-2', 'key-2', 'key-2'])
})

test('저장 응답을 잃고 목록과 상세를 오간 뒤 다시 보낸 접수와 메모는 한 번만 저장된다', async () => {
  const sender = createSender(counter())
  const saved = new Set()
  let lost = true
  answer = (_, init) => {
    if (init.method === 'GET') return reply(200, { items: [] })
    saved.add(init.headers['Idempotency-Key'])
    if (lost) throw new TypeError('network')
    return reply(201, { saved: true })
  }
  const receive = () => sender.send('/cases', { original: '문의' })
  const note = () => sender.send(`${casePath('case_1')}/notes`, { note: '확인' })
  await assert.rejects(receive(), { status: 0 })
  await readCase('case_1')
  await assert.rejects(note(), { status: 0 })
  lost = false
  await receive()
  await readCase('case_1')
  await note()
  assert.deepEqual([...saved], ['key-1', 'key-2'])
  await receive()
  await note()
  assert.deepEqual([...saved], ['key-1', 'key-2', 'key-3', 'key-4'])
})

test('재시도 키 범위는 같은 로그인·권한에서만 같다', () => {
  const me = { operator_id: 'op_me', expires_at: '2026-12-28T10:00:00Z', permissions: ['CASE_READ', 'CASE_WRITE'] }
  assert.equal(accessOf({ ...me, permissions: ['CASE_WRITE', 'CASE_READ'] }), accessOf(me))
  for (const changed of [{ operator_id: 'op_other' }, { expires_at: '2026-12-28T11:00:00Z' }, { permissions: ['CASE_READ'] }]) assert.notEqual(accessOf({ ...me, ...changed }), accessOf(me))
})

test('새 sender는 이전 sender의 미확정 키를 물려받지 않는다', async () => {
  const newKey = counter()
  answer = () => { throw new TypeError('network') }
  for (const sender of [createSender(newKey), createSender(newKey)]) await assert.rejects(sender.send('/cases', { a: 1 }), { status: 0 })
  assert.deepEqual(keys(), ['key-1', 'key-2'])
})

test('보내기 시작과 끝을 구독한 화면에 알리고, 떠난 화면에는 알리지 않는다', async () => {
  const sender = createSender(counter())
  const seen = []
  const leave = sender.subscribe(() => seen.push(sender.isBusy()))
  await sender.send('/a', {})
  answer = () => reply(500, null)
  await assert.rejects(sender.send('/a', {}), { status: 500 })
  leave()
  await assert.rejects(sender.send('/a', {}), { status: 500 })
  assert.deepEqual(seen, [true, false, true, false])
})

test('접수가 늦게 끝나도 그사이 새로 적용한 조건으로 목록을 다시 조회한다', async () => {
  const gate = deferred()
  answer = () => gate.promise
  let search = { query: 'box=OPEN', turn: 0 }
  const receiving = createSender(counter()).send('/cases', { a: 1 }).then(() => { search = nextSearch(search, null) })
  search = nextSearch(search, 'box=ALL&kind=LOST')
  gate.resolve(reply(201, { case_id: 'case_1' }))
  await receiving
  assert.deepEqual(search, { query: 'box=ALL&kind=LOST', turn: 2 })
  assert.deepEqual(nextSearch(search, ''), { query: '', turn: 3 })
})

test('403으로 끝난 POST만 권한 거부로 알리고, 다시 보내기 시작하면 지운다', async () => {
  const sender = createSender(counter())
  const seen = []
  sender.subscribe(() => seen.push([sender.isBusy(), sender.wasDenied()]))
  for (const status of [403, 500, 409, 403, 201]) {
    answer = () => reply(status, { saved: true })
    await sender.send('/cases', { a: 1 }).catch((e) => assert.equal(e.status, status))
  }
  answer = () => { throw new TypeError('network') }
  await assert.rejects(sender.send('/cases', { a: 1 }), { status: 0 })
  assert.deepEqual(seen.filter(([busy]) => busy).map(([, denied]) => denied), [false, false, false, false, false, false])
  assert.deepEqual(seen.filter(([busy]) => !busy).map(([, denied]) => denied), [true, false, false, true, false, false])
})

test('대리 접수가 거부되면 그사이 새로 적용한 조건으로 목록을 다시 조회하고, 다른 실패에는 그대로 둔다', async () => {
  for (const [status, turn] of [[403, 2], [500, 1], [422, 1]]) {
    const gate = deferred()
    answer = () => gate.promise
    const sender = createSender(counter())
    let search = { query: 'box=OPEN', turn: 0 }
    const receiving = sender.send('/cases', { a: 1 }).catch(() => { if (sender.wasDenied()) search = nextSearch(search, null) })
    search = nextSearch(search, 'box=ALL&kind=LOST')
    gate.resolve(reply(status, null))
    await receiving
    assert.deepEqual(search, { query: 'box=ALL&kind=LOST', turn })
  }
})

test('권한이 거부되면 다시 확인하는 동안 이전 원문과 메모를 지우고, 그 밖에는 유지한다', () => {
  const data = { detail: { original: '원문' }, events: [{ note: '메모' }] }
  assert.deepEqual(nextLoading({ data, error: '이전 실패' }, true), { data: undefined, loading: true })
  assert.deepEqual(nextLoading({ data, error: '이전 실패' }, false), { data, loading: true })
})

test('상세와 이력을 함께 읽고 ID를 주소에 안전하게 넣는다', async () => {
  answer = (url) => (url.endsWith('/events') ? reply(200, { items: [{ entry_id: 'evt_1' }] }) : reply(200, { case_id: 'a/b' }))
  assert.deepEqual(await readCase('a/b'), { detail: { case_id: 'a/b' }, events: [{ entry_id: 'evt_1' }] })
  assert.deepEqual(calls.map((call) => call.url).sort(), ['/api/v1/admin/cases/a%2Fb', '/api/v1/admin/cases/a%2Fb/events'])
  assert.equal(casePath('a/b'), '/cases/a%2Fb')
})

test('이력을 못 읽으면 상세만 보여 주지 않고 실패한다', async () => {
  answer = (url) => (url.endsWith('/events') ? reply(403, null, '권한 없음') : reply(200, { original: '원문' }))
  await assert.rejects(readCase('case_1'), { status: 403, message: '권한 없음' })
})

test('늦게 온 이전 응답은 버린다', async () => {
  const latest = createLatest()
  const [old, fresh] = [deferred(), deferred()]
  const seen = []
  const first = latest.run(() => old.promise, (result) => seen.push(result))
  const second = latest.run(() => fresh.promise, (result) => seen.push(result))
  fresh.resolve('새 내용')
  await second
  old.resolve('이전 내용')
  await first
  assert.deepEqual(seen, [{ data: '새 내용' }])
})

test('늦게 온 이전 실패도 버리고, 화면을 떠나면 아무것도 전하지 않는다', async () => {
  const latest = createLatest()
  const [old, left] = [deferred(), deferred()]
  const seen = []
  const first = latest.run(() => old.promise, (result) => seen.push(result))
  await latest.run(async () => '새 내용', (result) => seen.push(result))
  old.reject(new ApiError(500, '실패'))
  await first
  const last = latest.run(() => left.promise, (result) => seen.push(result))
  latest.cancel()
  left.resolve('떠난 뒤 도착한 원문')
  await last
  assert.deepEqual(seen, [{ data: '새 내용' }])
})

test('조회 실패는 이전 자료 없이 안내 문구만 전한다', async () => {
  const seen = []
  await createLatest().run(async () => { throw new ApiError(403, '권한이 없습니다.') }, (result) => seen.push(result))
  assert.deepEqual(seen, [{ error: '권한이 없습니다.' }])
  assert.equal(messageOf(new Error('내부 오류')), '잠시 후 다시 시도해 주세요.')
})

test('충돌·담당 변경은 다시 불러오고, 결과를 모르는 실패는 그대로 다시 보내게 둔다', () => {
  assert.deepEqual([403, 404, 409].map((status) => isStale(new ApiError(status, ''))), [true, true, true])
  assert.deepEqual([0, 400, 422, 500].map((status) => isStale(new ApiError(status, ''))), [false, false, false, false])
  assert.equal(isStale(new Error('x')), false)
})

test('상태와 담당자에 맞는 작업만 보인다', () => {
  const me = { operator_id: 'op_me', permissions: ['CASE_READ', 'CASE_WRITE'] }
  const shown = (status, assignee_id, operator = me) => Object.entries(actionsFor({ status, assignee_id }, operator)).filter(([, on]) => on).map(([name]) => name)
  assert.deepEqual(shown('RECEIVED', null), ['assign'])
  assert.deepEqual(shown('IN_PROGRESS', 'op_me'), ['transfer', 'note', 'resolve'])
  assert.deepEqual(shown('IN_PROGRESS', 'op_other'), ['takeOver'])
  assert.deepEqual(shown('RESOLVED', 'op_me'), ['reopen'])
  assert.deepEqual(shown('RESOLVED', 'op_other'), [])
  const reader = { operator_id: 'op_me', permissions: ['CASE_READ'] }
  for (const [status, assignee] of [['RECEIVED', null], ['IN_PROGRESS', 'op_me'], ['RESOLVED', 'op_me']]) assert.deepEqual(shown(status, assignee, reader), [])
})
