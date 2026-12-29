// 실행: node --test tests/cases.test.mjs (Node 24, web 폴더)
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'

const store = new Map([['moata-admin-token', 'token-1']])
globalThis.sessionStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: (k) => store.delete(k), clear: () => store.clear() }
globalThis.window = new EventTarget()

const { acceptReply, accessOf, actionsFor, addReply, casePath, createGate: openGate, createLatest, createSender, isReplyShown, isStale, messageOf, nextLoaded, nextLoading, nextSearch, readCase, readCases, readReply, restoreReplies, updateReply } = await import('../src/api/cases.ts')
const { ApiError } = await import('../src/api/client.ts')

/** 따로 정하지 않으면 대리 접수 결과를 바로 보이고 받았다고 알리는 화면처럼 쓴다. */
function createGate(newKey) {
  const gate = openGate(newKey)
  return { ...gate, write: (path, body, accept = () => true) => gate.write(path, body, accept) }
}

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

/** 새 탭처럼 저장소를 비우고 로그인만 남긴다. */
function restart() {
  store.clear()
  store.set('moata-admin-token', 'token-1')
  calls = []
}

beforeEach(() => {
  restart()
  answer = () => reply(200, { saved: true })
  globalThis.fetch = async (url, init) => {
    calls.push({ url, method: init.method, key: init.headers['Idempotency-Key'], token: init.headers.Authorization, body: init.body && JSON.parse(init.body) })
    return answer(url, init)
  }
})

const keys = () => calls.map((call) => call.key)

test('관련 기록 PATCH 유실 뒤 같은 내용은 같은 키로 다시 보낸다', async () => {
  const gate = openGate(counter())
  const path = '/cases/case_1/links'
  const body = { call_id: null, version: 2, reason: '기록 대조' }
  let save = () => { throw new TypeError('network') }
  answer = (url) => url.endsWith('/auth/me') ? reply(200, support) : save()
  await gate.enter('case_1')
  await assert.rejects(gate.write(path, body, undefined, 'PATCH'), { status: 0 })
  save = () => reply(200, { case_id: 'case_1', version: 3, links: [] })
  assert.equal((await gate.write(path, body, undefined, 'PATCH')).version, 3)
  assert.deepEqual(calls.filter((call) => call.method === 'PATCH'), [1, 2].map(() => ({
    url: `/api/v1/admin${path}`, method: 'PATCH', key: 'key-1', token: 'Bearer token-1', body,
  })))
})

test('관련 기록 PATCH 중 다른 화면 또는 로그인으로 바뀌면 늦은 자료를 버린다', async () => {
  for (const switchToken of [false, true]) {
    restart()
    const gate = openGate(counter())
    const mapped = deferred()
    const started = deferred()
    answer = (url, init) => {
      if (init.method === 'PATCH') {
        started.resolve()
        return mapped.promise
      }
      return reply(200, support)
    }
    await gate.enter('case_1')
    const saving = gate.write('/cases/case_1/links', { call_id: null, version: 2, reason: '기록 대조' }, undefined, 'PATCH')
    await started.promise
    if (switchToken) store.set('moata-admin-token', 'another-user')
    else {
      gate.leave()
      await gate.enter('case_2')
    }
    mapped.resolve(reply(200, { case_id: 'case_1', links: [] }))
    assert.equal(await saving, undefined)
    assert.deepEqual(gate.read().open?.operator, switchToken ? undefined : support)
  }
})

test('권한 확인을 마친 순간 상세 화면을 떠나면 이전 PATCH를 보내지 않는다', async () => {
  const gate = openGate(counter())
  answer = () => reply(200, support)
  await gate.enter('case_1')
  const originalGet = sessionStorage.getItem
  let reads = 0
  let opened
  sessionStorage.getItem = (key) => {
    // check가 방금 받은 /auth/me를 토큰과 대조한 뒤, write가 이어지기 전에 화면을 바꾼다.
    if (++reads === 4) queueMicrotask(() => {
      gate.leave()
      opened = gate.enter('case_2')
    })
    return originalGet(key)
  }
  try {
    assert.equal(await gate.write('/cases/case_1/links', { call_id: null, version: 2, reason: '기록 대조' }, undefined, 'PATCH'), undefined)
    assert.ok(opened)
    await opened
    assert.equal(gate.read().place, 'case_2')
    assert.equal(calls.filter((call) => call.method === 'PATCH').length, 0)
  } finally {
    sessionStorage.getItem = originalGet
  }
})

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
    if (init.method === 'GET') return reply(200, { case_id: 'case_1', items: [] })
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

test('재시도 키 범위는 같은 로그인·역할·권한에서만 같다', () => {
  const me = { operator_id: 'op_me', expires_at: '2026-12-28T10:00:00Z', role: 'CUSTOMER_SUPPORT', permissions: ['CASE_READ', 'CASE_WRITE'] }
  assert.equal(accessOf({ ...me, permissions: ['CASE_WRITE', 'CASE_READ'] }), accessOf(me))
  for (const changed of [{ operator_id: 'op_other' }, { expires_at: '2026-12-28T11:00:00Z' }, { role: 'ADMIN' }, { permissions: ['CASE_READ'] }]) assert.notEqual(accessOf({ ...me, ...changed }), accessOf(me))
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

const support = {
  operator_id: 'op_me', display_name: '이하늘', role: 'CUSTOMER_SUPPORT', expires_at: '2026-12-28T10:00:00Z',
  permissions: ['CASE_READ', 'CASE_WRITE', 'DRIVER_READ', 'TRIP_READ', 'PAYMENT_READ'],
}
const admin = { ...support, role: 'ADMIN', permissions: [...support.permissions, 'DRIVER_REVIEW', 'PAYMENT_WRITE', 'AUDIT_READ'] }
const FIRST = /저장 여부를 먼저 확인/
const offline = () => { throw new TypeError('network') }
const paths = () => calls.map((call) => `${call.method} ${call.url.slice('/api/v1/admin'.length)}`)
const posted = () => calls.filter((call) => call.method === 'POST').map((call) => call.key)

/** 로그인 확인(GET /auth/me)과 저장(POST)에 따로 답한다. */
function serve(me, save = () => reply(201, { saved: true })) {
  answer = (url, init) => (url.endsWith('/auth/me') ? me() : save(url, init))
}

/** 대리 접수는 보내기 전에 검증값을 계산하므로 시간으로 기다린다. */
async function until(ready) {
  for (let i = 0; i < 1000 && !ready(); i++) await new Promise((next) => setTimeout(next, 5))
  assert.ok(ready())
}

const SLOT = 'moata-admin-receive:op_me'
const DIFFERENT = { status: 0, message: /내용이 달라/ }
const inquiry = { reporter_type: 'CUSTOMER', reporter_id: 'cus_secret', category: 'CALL', priority: 'NORMAL', original: '비밀 원문', kind: 'INQUIRY' }

test('들어올 때와 오갈 때마다 확인이 끝난 뒤에만 열고, 같은 로그인이면 결과를 모르는 요청의 키를 지킨다', async () => {
  const gate = createGate(counter())
  serve(() => reply(200, support), offline)
  const entering = gate.enter('')
  assert.deepEqual(gate.read(), { place: '', checking: true, open: undefined })
  assert.equal(await gate.write('/cases', { a: 1 }), undefined)
  await entering
  const { sender } = gate.read().open
  await assert.rejects(gate.write('/cases', { a: 1 }), { status: 0 })
  for (const place of ['case_1', '']) {
    gate.leave()
    assert.equal(gate.read().open, undefined)
    await gate.enter(place)
    assert.equal(gate.read().place, place)
    assert.equal(gate.read().open.sender, sender)
  }
  await assert.rejects(gate.write('/cases', { a: 1 }), { status: 0 })
  assert.equal(gate.read().open.notice, undefined)
  assert.deepEqual(posted(), ['key-1', 'key-1'])
  assert.deepEqual(paths(), ['GET /auth/me', 'GET /auth/me', 'POST /cases', 'GET /auth/me', 'GET /auth/me', 'GET /auth/me', 'POST /cases'])
})

test('확인을 기다리는 동안 가리고, 여러 번 눌러도 한 번만 확인하고 한 번만 보낸다', async () => {
  const gate = createGate(counter())
  serve(() => reply(200, support))
  await gate.enter('')
  const slow = deferred()
  serve(() => slow.promise)
  const clicks = [{ a: 1 }, { a: 1 }, { a: 2 }].map((body) => gate.write('/cases', body))
  assert.equal(gate.read().checking, true)
  assert.deepEqual(posted(), [])
  slow.resolve(reply(200, support))
  assert.deepEqual(await Promise.all(clicks), [{ saved: true }, undefined, undefined])
  assert.equal(gate.read().checking, false)
  assert.deepEqual(paths(), ['GET /auth/me', 'GET /auth/me', 'POST /cases'])
})

test('화면을 다시 열 때는 이미 보내는 중이라, 응답 전에 다시 눌러도 보내지 않는다', async () => {
  const gate = createGate(counter())
  const late = deferred()
  serve(() => reply(200, support), () => late.promise)
  await gate.enter('')
  const { sender } = gate.read().open
  const busyWhenShown = []
  gate.subscribe(() => { if (!gate.read().checking) busyWhenShown.push(sender.isBusy()) })
  const sending = gate.write('/cases', { a: 1 })
  await until(() => sender.isBusy())
  assert.deepEqual(busyWhenShown, [true])
  assert.equal(await gate.write('/cases', { a: 1 }), undefined)
  late.resolve(reply(201, { saved: true }))
  assert.deepEqual(await sending, { saved: true })
  assert.deepEqual(posted(), ['key-1'])
})

test('C-D1: 로그인을 유지한 채 고객 지원에서 관리자가 되면 403이 없어도 이전 키와 쓰기 의도를 버린다', async () => {
  const gate = createGate(counter())
  let me = support
  let save = offline
  serve(() => reply(200, me), () => save())
  await gate.enter('case_1')
  const old = gate.read().open.sender
  const note = () => gate.write('/cases/case_1/notes', { note: '확인' })
  await assert.rejects(note(), { status: 0 })

  me = admin
  save = () => reply(201, { saved: true })
  assert.equal(await note(), undefined)
  assert.deepEqual(posted(), ['key-1'])
  const { open } = gate.read()
  assert.equal(open.operator.role, 'ADMIN')
  assert.notEqual(open.sender, old)
  assert.equal(open.sender.hasUnsettled(), false)
  assert.match(open.notice, FIRST)

  assert.deepEqual(await note(), { saved: true })
  assert.deepEqual(posted(), ['key-1', 'key-2'])
  assert.equal(gate.read().open.notice, undefined)
})

test('보내는 중에 역할이 바뀌어 다시 들어오면 이전 요청의 늦은 성공은 전하지 않고, 같은 내용을 원래 키로 보내 결과를 받게 한다', async () => {
  const gate = createGate(counter())
  const late = deferred()
  let me = support
  let save = () => late.promise
  serve(() => reply(200, me), () => save())
  await gate.enter('')
  const old = gate.read().open.sender
  const sending = gate.write('/cases', { a: 1 })
  await until(() => old.isBusy())
  me = admin
  gate.leave()
  await gate.enter('')
  const now = gate.read()
  assert.notEqual(now.open.sender, old)
  assert.equal(now.open.sender.isBusy(), false)
  assert.equal(now.open.receive, 'recover')
  assert.equal(now.open.draining, true)
  late.resolve(reply(201, { case_id: 'case_1' }))
  assert.equal(await sending, undefined)
  assert.equal(now.open.notice, undefined)
  assert.deepEqual(gate.read().open, { ...now.open, draining: false, round: now.open.round + 1 })
  assert.equal(store.has(SLOT), true)

  save = () => reply(201, { case_id: 'case_1' })
  assert.deepEqual(await gate.write('/cases', { a: 1 }), { case_id: 'case_1' })
  assert.deepEqual(posted(), ['key-1', 'key-1'])
  assert.equal(gate.read().open.receive, 'ready')
  assert.equal(store.has(SLOT), false)
})

test('P1-1: 버린 대리 접수가 진행 중이면 다시 접수하지 못하고, 끝난 뒤 처음 요청의 거절이 확인된 경우에만 새 키를 쓴다', async () => {
  const endings = [
    [() => reply(201, { case_id: 'case_1' }), 'recover', 'key-1'], [() => reply(403, null), 'ready', 'key-2'],
    [() => reply(500, null), 'recover', 'key-1'], [offline, 'recover', 'key-1'],
  ]
  for (const lose of [() => reply(200, admin), offline]) {
    for (const [end, receivable, nextKey] of endings) {
      restart()
      const gate = createGate(counter())
      const late = deferred()
      let me = () => reply(200, support)
      let save = () => late.promise.then((finish) => finish())
      serve(() => me(), (_, init) => (init.method === 'GET' ? reply(200, { items: [], page: 1, size: 100, total_count: 0 }) : save()))
      const receive = () => gate.write('/cases', { original: '문의' })
      const list = () => gate.look(() => readCases('box=OPEN&size=100'))
      await gate.enter('')
      const first = receive()
      await until(() => posted().length === 1)

      me = lose
      gate.leave()
      await gate.enter('case_1')
      if (lose === offline) {
        assert.ok(gate.read().error)
        me = () => reply(200, support)
      }
      gate.leave()
      await gate.enter('')
      const { round } = gate.read().open
      assert.equal(gate.read().open.draining, true)
      assert.equal((await list()).total_count, 0)
      assert.equal(gate.read().open.receive, 'recover')
      assert.equal(await receive(), undefined)
      assert.deepEqual(posted(), ['key-1'])

      save = () => reply(201, { saved: true })
      late.resolve(end)
      assert.equal(await first, undefined)
      assert.equal(gate.read().open.draining, false)
      assert.equal(gate.read().open.round, round + 1)
      assert.equal(gate.read().open.receive, receivable)
      assert.deepEqual(await receive(), { saved: true })
      assert.deepEqual(posted(), ['key-1', nextKey])
    }
  }
})

const reviewer = { ...support, role: 'DRIVER_REVIEWER', permissions: ['DRIVER_READ', 'DRIVER_REVIEW'] }
const refuse = () => reply(403, null, '권한 없음')
const settled = () => new Promise((next) => setTimeout(next, 5))

test('P1-2: 응답을 잃은 뒤 문의 조회가 403이면 화면을 바로 버리고, 권한을 되찾아 같은 내용을 넣으면 원래 키로 접수한다', async () => {
  const lookups = [
    ['', () => readCases('box=ALL&kind=LOST&page=1'), refuse],
    ['', () => readCases('box=OPEN&page=2'), refuse],
    ['', () => readCases('box=OPEN&size=100'), refuse],
    ['case_1', () => readCase('case_1'), refuse],
    ['case_1', () => readCase('case_1'), (url) => (url.endsWith('/events') ? reply(200, { items: [] }) : refuse())],
    ['case_1', () => readCase('case_1'), (url) => (url.endsWith('/events') ? settled().then(refuse) : reply(500, null))],
  ]
  for (const [place, job, forbid] of lookups) {
    restart()
    const gate = createGate(counter())
    let me = support
    let save = offline
    serve(() => reply(200, me), (url) => save(url))
    const receive = () => gate.write('/cases', { original: '문의' })
    await gate.enter('')
    const old = gate.read().open.sender
    await assert.rejects(receive(), { status: 0 })
    gate.leave()
    await gate.enter(place)
    assert.equal(gate.read().open.sender, old)

    me = reviewer
    save = forbid
    assert.equal(await gate.look(job), undefined)
    assert.deepEqual(gate.read(), { place, checking: false, error: '권한 없음' })
    const asked = calls.length
    assert.equal(await receive(), undefined)
    await settled()
    assert.equal(calls.length, asked)

    me = support
    save = () => reply(201, { saved: true })
    await gate.enter('')
    assert.notEqual(gate.read().open.sender, old)
    assert.equal(gate.read().open.receive, 'recover')
    assert.deepEqual(posted(), ['key-1'])
    assert.deepEqual(await receive(), { saved: true })
    assert.deepEqual(posted(), ['key-1', 'key-1'])
  }
})

test('조회가 거절된 뒤 문의 권한이 없는 역할로 다시 확인해도, 권한을 되찾으면 버린 메모를 확인하라고 알린다', async () => {
  const gate = createGate(counter())
  let me = support
  let save = offline
  serve(() => reply(200, me), () => save())
  await gate.enter('case_1')
  await assert.rejects(gate.write('/cases/case_1/notes', { note: '확인' }), { status: 0 })
  me = reviewer
  save = refuse
  await gate.look(() => readCase('case_1'))
  await gate.enter('case_1')
  assert.equal(gate.read().open.operator.role, 'DRIVER_REVIEWER')
  me = support
  await gate.enter('case_1')
  assert.match(gate.read().open.notice, FIRST)
  assert.equal(gate.read().open.receive, 'ready')
})

test('이미 버린 접근의 늦은 조회 응답은 자료든 거절이든 다시 연 화면에 전하지 않는다', async () => {
  for (const end of [() => reply(200, { items: [] }), refuse, () => reply(500, null), offline]) {
    const gate = createGate(counter())
    const late = deferred()
    serve(() => reply(200, support), (url) => (url.includes('page=1') ? late.promise.then((finish) => finish()) : refuse()))
    await gate.enter('')
    const old = gate.look(() => readCases('page=1'))
    await gate.look(() => readCases('page=2'))
    await gate.enter('')
    const now = gate.read()
    late.resolve(end)
    assert.equal(await old, undefined)
    assert.equal(gate.read(), now)
  }
})

test('보내기 전 확인 중에 조회가 거절되면 보내지 않고, 보내는 중에 거절되면 끝날 때까지 새로 보내지 않는다', async () => {
  const gate = createGate(counter())
  const [slow, late] = [deferred(), deferred()]
  let me = () => reply(200, support)
  serve(() => me(), (_, init) => (init.method === 'GET' ? refuse() : late.promise))
  const receive = () => gate.write('/cases', { a: 1 })
  const list = () => gate.look(() => readCases('box=OPEN'))
  await gate.enter('')
  me = () => slow.promise
  const waiting = receive()
  await until(() => calls.length === 2)
  await list()
  slow.resolve(reply(200, support))
  assert.equal(await waiting, undefined)
  assert.equal(gate.read().error, '권한 없음')
  assert.deepEqual(posted(), [])
  assert.equal(store.has(SLOT), false)

  me = () => reply(200, support)
  await gate.enter('')
  assert.match(gate.read().open.notice, FIRST)
  assert.equal(gate.read().open.receive, 'ready')
  const sending = receive()
  await until(() => posted().length === 1)
  await list()
  await gate.enter('')
  assert.equal(gate.read().open.draining, true)
  assert.equal(gate.read().open.receive, 'recover')
  assert.equal(await receive(), undefined)
  late.resolve(reply(201, { saved: true }))
  assert.equal(await sending, undefined)
  assert.equal(gate.read().open.draining, false)
  assert.equal(gate.read().open.receive, 'recover')
  assert.equal(gate.read().open.notice, undefined)
  assert.equal(posted().length, 1)
})

test('담당자가 달라 POST가 403이거나 조회가 다른 이유로 실패하면 화면과 키를 지킨다', async () => {
  const gate = createGate(counter())
  let save = offline
  serve(() => reply(200, support), () => save())
  await gate.enter('case_1')
  const { sender } = gate.read().open
  const note = () => gate.write('/cases/case_1/notes', { note: '확인' })
  await assert.rejects(note(), { status: 0 })
  save = refuse
  await assert.rejects(note(), { status: 403 })
  for (const status of [404, 500]) {
    save = () => reply(status, null)
    await assert.rejects(gate.look(() => readCase('case_1')), { status })
  }
  assert.equal(gate.read().open.sender, sender)
  save = () => reply(201, { saved: true })
  await note()
  assert.deepEqual(posted(), ['key-1', 'key-1', 'key-1'])
})

test('보내기 전 확인 중에 화면을 옮기면 보내지 않고 알리며, 늦게 온 확인 결과는 버린다', async () => {
  const gate = createGate(counter())
  serve(() => reply(200, support))
  await gate.enter('')
  const slow = deferred()
  serve(() => slow.promise)
  const writing = gate.write('/cases', { a: 1 })
  gate.leave()
  serve(() => reply(200, support))
  await gate.enter('case_1')
  const now = gate.read()
  assert.match(now.open.notice, FIRST)
  slow.resolve(reply(200, admin))
  assert.equal(await writing, undefined)
  assert.equal(gate.read(), now)
  assert.deepEqual(posted(), [])
})

test('로그인을 확인하지 못하면 보내지 않고 이전 화면과 키를 버린 뒤, 다시 확인돼야 연다', async () => {
  for (const failed of [offline, () => reply(500, null), () => reply(401, null), () => reply(200, null)]) {
    calls = []
    const gate = createGate(counter())
    let me = () => reply(200, support)
    serve(() => me(), offline)
    await gate.enter('case_1')
    const note = () => gate.write('/cases/case_1/notes', { note: '확인' })
    await assert.rejects(note(), { status: 0 })
    me = failed
    assert.equal(await note(), undefined)
    assert.equal(gate.read().open, undefined)
    assert.equal(gate.read().checking, false)
    assert.ok(gate.read().error)
    assert.equal(await note(), undefined)
    assert.deepEqual(posted(), ['key-1'])
    me = () => reply(200, support)
    await gate.enter('case_1')
    assert.match(gate.read().open.notice, FIRST)
    await assert.rejects(note(), { status: 0 })
    assert.deepEqual(posted(), ['key-1', 'key-2'])
  }
})

test('로그아웃하고 다른 운영자가 들어오면 이전 키도 안내도 넘기지 않고, 원래 운영자가 돌아오면 원래 키를 쓴다', async () => {
  const gate = createGate(counter())
  serve(() => reply(200, support), offline)
  await gate.enter('')
  const old = gate.read().open.sender
  await assert.rejects(gate.write('/cases', { a: 1 }), { status: 0 })
  store.delete('moata-admin-token')
  gate.leave()
  store.set('moata-admin-token', 'token-2')
  serve(() => reply(200, { ...support, operator_id: 'op_other' }), offline)
  await gate.enter('')
  assert.notEqual(gate.read().open.sender, old)
  assert.equal(gate.read().open.notice, undefined)
  assert.equal(gate.read().open.receive, 'ready')
  await assert.rejects(gate.write('/cases', { a: 1 }), { status: 0 })
  assert.deepEqual(posted(), ['key-1', 'key-2'])

  store.delete('moata-admin-token')
  gate.leave()
  store.set('moata-admin-token', 'token-3')
  serve(() => reply(200, { ...support, expires_at: '2026-12-28T20:00:00Z' }))
  await gate.enter('')
  assert.equal(gate.read().open.receive, 'recover')
  assert.deepEqual(await gate.write('/cases', { a: 1 }), { saved: true })
  assert.deepEqual(posted(), ['key-1', 'key-2', 'key-1'])
  assert.equal(store.has('moata-admin-receive:op_other'), true)
})

test('문의 화면을 아주 떠나면 늦게 끝난 확인이 보내지 않고, 새 화면은 같은 내용을 원래 키로 보낸다', async () => {
  const newKey = counter()
  const gate = createGate(newKey)
  serve(() => reply(200, support), offline)
  await gate.enter('')
  await assert.rejects(gate.write('/cases', { a: 1 }), { status: 0 })
  const slow = deferred()
  serve(() => slow.promise, offline)
  const writing = gate.write('/cases', { a: 1 })
  gate.leave()
  const left = gate.read()
  slow.resolve(reply(200, support))
  assert.equal(await writing, undefined)
  assert.equal(gate.read(), left)
  assert.deepEqual(left, { place: null, checking: false })
  assert.deepEqual(posted(), ['key-1'])

  const next = createGate(newKey)
  serve(() => reply(200, support), offline)
  await next.enter('')
  assert.equal(next.read().open.receive, 'recover')
  await assert.rejects(next.write('/cases', { a: 2 }), DIFFERENT)
  await assert.rejects(next.write('/cases', { a: 1 }), { status: 0 })
  assert.deepEqual(posted(), ['key-1', 'key-1'])
})

test('권한이 바뀌거나 확인에 실패해 대리 접수를 버리면, 상세에 다녀와도 같은 내용을 원래 키로만 접수한다', async () => {
  for (const [changed, again] of [[() => reply(200, admin), admin], [offline, support], [() => reply(500, null), support]]) {
    restart()
    const gate = createGate(counter())
    let me = () => reply(200, support)
    let save = offline
    serve(() => me(), () => save())
    const receive = () => gate.write('/cases', { a: 1 })
    await gate.enter('')
    assert.equal(gate.read().open.receive, 'ready')
    await assert.rejects(receive(), { status: 0 })
    assert.equal(gate.read().open.receive, 'recover')
    me = changed
    save = () => reply(201, { saved: true })
    assert.equal(await receive(), undefined)
    me = () => reply(200, again)
    for (const place of ['', 'case_1', '']) {
      gate.leave()
      await gate.enter(place)
      assert.equal(gate.read().open.receive, 'recover')
    }
    await assert.rejects(gate.write('/cases', { a: 2 }), DIFFERENT)
    assert.equal(gate.read().checking, false)
    assert.deepEqual(posted(), ['key-1'])

    assert.deepEqual(await receive(), { saved: true })
    assert.deepEqual(posted(), ['key-1', 'key-1'])
    assert.equal(gate.read().open.receive, 'ready')
    assert.equal(gate.read().open.notice, undefined)
    gate.leave()
    await gate.enter('')
    assert.equal(gate.read().open.receive, 'ready')
    assert.deepEqual(await receive(), { saved: true })
    assert.deepEqual(posted(), ['key-1', 'key-1', 'key-2'])
  }
})

test('PR #219 5076758163: 브라우저만 시간 초과된 접수가 늦게 저장돼도, 잘린 목록과 상관없이 키와 저장은 하나다', async () => {
  const gate = createGate(counter())
  const saved = new Set()
  const raw = []
  const commit = (init) => saved.add(init.headers['Idempotency-Key'])
  let me = support
  let commitLate
  let post = (init) => {
    commitLate = () => commit(init)
    throw new TypeError('timeout')
  }
  const page = { items: Array.from({ length: 100 }, (_, i) => ({ case_id: `case_${i}` })), page: 1, size: 100, total_count: 105 }
  serve(() => reply(200, me), (_, init) => {
    if (init.method === 'GET') return reply(200, page)
    raw.push(init.body)
    return post(init)
  })
  await gate.enter('')
  await assert.rejects(gate.write('/cases', inquiry), { status: 0 })

  me = admin
  assert.equal(await gate.write('/cases', inquiry), undefined)
  post = (init) => {
    commit(init)
    return reply(201, { case_id: 'case_new' })
  }
  for (const query of ['box=OPEN&size=100', 'box=ALL&page=2', 'box=ALL&keyword=x']) assert.equal((await gate.look(() => readCases(query))).total_count, 105)
  assert.equal(gate.read().open.receive, 'recover')
  for (const other of [{ original: '다른 문의' }, { reporter_id: 'cus_other' }, { priority: 'HIGH' }]) await assert.rejects(gate.write('/cases', { ...inquiry, ...other }), DIFFERENT)
  assert.deepEqual(posted(), ['key-1'])

  assert.deepEqual(await gate.write('/cases', inquiry), { case_id: 'case_new' })
  commitLate()
  assert.deepEqual(posted(), ['key-1', 'key-1'])
  assert.deepEqual([...saved], ['key-1'])
  assert.equal(raw[0], raw[1])
})

test('복구 기록에는 키와 검증값만 두고, 새로고침하고 다시 로그인해도 여러 번 누른 복구를 한 번만 보낸다', async () => {
  const before = createGate(counter())
  serve(() => reply(200, support), offline)
  await before.enter('')
  await assert.rejects(before.write('/cases', inquiry), { status: 0 })
  const text = store.get(SLOT)
  assert.deepEqual(Object.keys(JSON.parse(text)).sort(), ['check', 'key', 'retried'])
  for (const secret of ['token-1', inquiry.reporter_id, inquiry.original]) assert.equal(text.includes(secret), false)

  store.set('moata-admin-token', 'token-2')
  const after = createGate(() => 'new-key')
  serve(() => reply(200, { ...support, expires_at: '2026-12-28T20:00:00Z' }))
  await after.enter('')
  assert.deepEqual(posted(), ['key-1'])
  assert.deepEqual(await Promise.all([1, 2, 3].map(() => after.write('/cases', inquiry))), [{ saved: true }, undefined, undefined])
  assert.deepEqual(posted(), ['key-1', 'key-1'])
  assert.equal(store.has(SLOT), false)
})

test('처음 보낸 요청이 거절되면 기록을 지우고, 복구하다 거절되면 원래 키를 지킨다', async () => {
  for (const status of [400, 401, 403, 404, 409, 422]) {
    for (const lost of [false, true]) {
      restart()
      const gate = createGate(counter())
      let save = offline
      serve(() => reply(200, support), () => save())
      const receive = () => gate.write('/cases', inquiry)
      await gate.enter('')
      if (lost) await assert.rejects(receive(), { status: 0 })
      save = () => reply(status, null)
      await receive().catch((e) => assert.equal(e.status, status))
      assert.equal(store.has(SLOT), lost)

      store.set('moata-admin-token', 'token-1') // 401이면 클라이언트가 로그인을 지울 수 있다
      gate.leave()
      await gate.enter('')
      assert.equal(gate.read().open.receive, lost ? 'recover' : 'ready')
      save = () => reply(201, { saved: true })
      assert.deepEqual(await receive(), { saved: true })
      assert.deepEqual(posted(), lost ? ['key-1', 'key-1', 'key-1'] : ['key-1', 'key-2'])
    }
  }
})

test('보내기 전 확인 중에 로그인이 바뀌거나 사라지면 기록도 요청도 만들지 않고 화면을 닫는다', async () => {
  for (const change of [() => store.set('moata-admin-token', 'token-2'), () => store.delete('moata-admin-token')]) {
    restart()
    const gate = createGate(counter())
    serve(() => reply(200, support))
    await gate.enter('')
    serve(() => {
      change()
      return reply(200, support)
    })
    assert.equal(await gate.write('/cases', inquiry), undefined)
    assert.equal(gate.read().open, undefined)
    assert.ok(gate.read().error)
    assert.deepEqual(posted(), [])
    assert.equal(store.has(SLOT), false)
  }
})

test('보내는 중에 로그인이 바뀌면 늦은 성공을 화면에 전하지 않고, 기록을 남겨 원래 키로만 다시 보낸다', async () => {
  const gate = createGate(counter())
  const late = deferred()
  let save = () => late.promise
  serve(() => reply(200, support), () => save())
  await gate.enter('')
  const sending = gate.write('/cases', inquiry)
  await until(() => posted().length === 1)
  store.set('moata-admin-token', 'token-2')
  late.resolve(reply(201, { case_id: 'case_1' }))
  assert.equal(await sending, undefined)
  assert.equal(gate.read().open, undefined)
  assert.ok(gate.read().error)
  assert.equal(store.has(SLOT), true)

  save = () => reply(201, { case_id: 'case_1' })
  await gate.enter('')
  assert.equal(gate.read().open.receive, 'recover')
  assert.deepEqual(await gate.write('/cases', inquiry), { case_id: 'case_1' })
  assert.deepEqual(posted(), ['key-1', 'key-1'])
  assert.equal(store.has(SLOT), false)
})

test('다른 운영자는 이전 운영자의 접수가 언제 저장되든 새 키로 접수하고, 돌아온 운영자는 원래 키로 결과를 받는다', async () => {
  for (const savedFirst of [false, true]) {
    restart()
    const gate = createGate(counter())
    const late = deferred()
    let me = support
    let save = () => late.promise
    serve(() => reply(200, me), () => save())
    await gate.enter('')
    const sending = gate.write('/cases', inquiry)
    await until(() => posted().length === 1)
    store.set('moata-admin-token', 'token-2')
    me = { ...support, operator_id: 'op_other' }
    save = () => reply(201, { saved: true })
    gate.leave()
    const finish = async () => {
      const now = gate.read()
      late.resolve(reply(201, { case_id: 'case_1' }))
      assert.equal(await sending, undefined)
      assert.equal(gate.read(), now)
      assert.equal(store.has(SLOT), true)
    }
    if (savedFirst) await finish()
    await gate.enter('')
    const { draining, receive, notice } = gate.read().open
    assert.deepEqual({ draining, receive, notice }, { draining: false, receive: 'ready', notice: undefined })
    assert.deepEqual(await gate.write('/cases', inquiry), { saved: true })
    assert.deepEqual(posted(), ['key-1', 'key-2'])
    if (!savedFirst) await finish()

    store.set('moata-admin-token', 'token-3')
    me = support
    gate.leave()
    await gate.enter('')
    assert.equal(gate.read().open.receive, 'recover')
    assert.deepEqual(await gate.write('/cases', inquiry), { saved: true })
    assert.deepEqual(posted(), ['key-1', 'key-2', 'key-1'])
    assert.equal(store.has(SLOT), false)
  }
})

test('떠난 화면의 접수가 새 화면이 열리기 전이나 뒤에 저장돼도, 같은 운영자는 원래 키로만 다시 보내고 저장은 하나다', async () => {
  const departures = {
    '다른 메뉴로 이동': (gate) => gate.leave(),
    '권한 변경': (gate, become) => {
      become(admin)
      gate.leave()
    },
    '다시 로그인': (gate, become) => {
      store.set('moata-admin-token', 'token-2')
      become({ ...support, expires_at: '2026-12-28T20:00:00Z' })
      gate.leave()
    },
    '조회 403으로 폐기': (gate) => gate.look(() => readCases('box=OPEN')),
  }
  for (const [name, depart] of Object.entries(departures)) {
    for (const opensFirst of [true, false]) {
      const why = `${name}, 새 화면이 ${opensFirst ? '저장 전' : '저장 뒤'}에 열림`
      restart()
      const newKey = counter()
      const late = deferred()
      const raw = []
      const saved = new Map()
      let me = support
      // 서버처럼 같은 키에는 처음 저장한 결과를 다시 준다
      serve(() => reply(200, me), async (_, init) => {
        if (init.method === 'GET') return refuse()
        const key = init.headers['Idempotency-Key']
        raw.push(init.body)
        if (!saved.has(key)) saved.set(key, { case_id: `case_${key}` })
        await late.promise
        return reply(201, saved.get(key))
      })
      const old = createGate(newKey)
      await old.enter('')
      const sending = old.write('/cases', inquiry)
      await until(() => posted().length === 1)
      await depart(old, (operator) => { me = operator })

      const next = createGate(newKey)
      if (opensFirst) await next.enter('')
      late.resolve()
      assert.equal(await sending, undefined, why)
      if (!opensFirst) await next.enter('')

      assert.equal(next.read().open.receive, 'recover', why)
      assert.equal(next.read().open.notice, undefined, why)
      assert.deepEqual(posted(), ['key-1'], why)
      await assert.rejects(next.write('/cases', { ...inquiry, original: '다른 문의' }), DIFFERENT, why)
      assert.deepEqual(await next.write('/cases', inquiry), { case_id: 'case_key-1' }, why)
      assert.deepEqual(posted(), ['key-1', 'key-1'], why)
      assert.equal(raw[0], raw[1], why)
      assert.deepEqual([...saved.keys()], ['key-1'], why)

      // 결과를 직접 받은 뒤에는 같은 내용도 새 문의다
      assert.equal(store.has(SLOT), false, why)
      assert.equal(next.read().open.receive, 'ready', why)
      assert.deepEqual(await next.write('/cases', inquiry), { case_id: 'case_key-2' }, why)
    }
  }
})

/** 화면이 받은 결과를 준다. 받지 못했으면 undefined다. */
async function take(gate, body) {
  const shown = []
  const result = await gate.write('/cases', body, (item) => {
    shown.push(item)
    return true
  })
  return shown[0] ?? result
}

test('PR #219 P1: 201을 처리한 직후 폼이 이어지기 전에 목록 조회가 403이어도, 결과와 복구 기록을 함께 잃지 않는다', async () => {
  const gate = createGate(counter())
  const denied = deferred()
  serve(() => reply(200, support), () => reply(201, { case_id: 'case_1' }))
  await gate.enter('')
  const { sender } = gate.read().open
  const listing = gate.look(() => denied.promise)
  // 보내기가 끝났다고 알리는 때는 응답 콜백 뒤이고 write의 결과가 나오기 전이다
  sender.subscribe(() => { if (!sender.isBusy()) denied.reject(new ApiError(403, '권한 없음')) })
  const received = await take(gate, inquiry)
  await listing
  assert.equal(gate.read().error, '권한 없음')
  assert.ok(received || store.has(SLOT), '결과도 복구 기록도 없다')
  assert.deepEqual(received, { case_id: 'case_1' })
  assert.equal(store.has(SLOT), false)
  await gate.enter('')
  assert.equal(gate.read().open.receive, 'ready')
  assert.deepEqual(posted(), ['key-1'])
})

test('PR #219 P1: 접수 201과 목록 403이 어떤 순서로 와도 받은 결과의 기록만 지우고, 못 받으면 원래 키로 한 건만 저장한다', async () => {
  // Response 본문을 읽는 시간에 좌우되지 않게, 두 응답의 간격을 마이크로태스크 수로만 정한다
  const plain = (status, data, message) => ({ ok: status < 400, status, json: async () => ({ data, message }) })
  const outcomes = new Set()
  for (let gap = -4; gap <= 4; gap++) {
    const why = `403이 201보다 ${gap}칸 뒤`
    restart()
    const gate = createGate(counter())
    const answered = deferred()
    const after = async (ticks, response) => {
      await answered.promise
      for (let i = 0; i < ticks; i++) await undefined
      return response
    }
    const saved = new Map()
    const raw = []
    let me = support
    serve(() => reply(200, me), (_, init) => {
      if (init.method === 'GET') return after(Math.max(gap, 0), plain(403, null, '권한 없음'))
      const key = init.headers['Idempotency-Key']
      raw.push(init.body)
      if (!saved.has(key)) saved.set(key, { case_id: `case_${key}` })
      return after(Math.max(-gap, 0), plain(201, saved.get(key)))
    })
    await gate.enter('')
    const sending = take(gate, inquiry)
    await until(() => posted().length === 1)
    const listing = gate.look(() => readCases('box=OPEN'))
    answered.resolve()
    const received = await sending
    await listing
    outcomes.add(received !== undefined)
    assert.equal(store.has(SLOT), received === undefined, why)
    assert.equal(gate.read().error, '권한 없음', why)

    me = { ...support, operator_id: 'op_other' }
    await gate.enter('')
    assert.equal(gate.read().open.receive, 'ready', why)
    assert.equal(gate.read().open.notice, undefined, why)
    assert.deepEqual(await take(gate, inquiry), { case_id: 'case_key-2' }, why)

    me = support
    await gate.enter('')
    assert.deepEqual(posted(), ['key-1', 'key-2'], why)
    assert.equal(gate.read().open.receive, received ? 'ready' : 'recover', why)
    if (received) {
      assert.deepEqual(received, { case_id: 'case_key-1' }, why)
      continue
    }
    await assert.rejects(take(gate, { ...inquiry, original: '다른 문의' }), DIFFERENT, why)
    assert.deepEqual(await take(gate, inquiry), { case_id: 'case_key-1' }, why)
    assert.deepEqual(posted(), ['key-1', 'key-2', 'key-1'], why)
    assert.equal(raw[2], raw[0], why)
    assert.deepEqual([...saved.keys()], ['key-1', 'key-2'], why)
    assert.equal(store.has(SLOT), false, why)
    assert.equal(gate.read().open.receive, 'ready', why)
  }
  assert.equal(outcomes.size, 2) // 받은 순서와 못 받은 순서를 모두 지났다
})

test('화면이 받았다고 알려야만 기록을 지우고, 그 전에 떠나거나 로그인이 바뀌면 결과를 넘기지 않는다', async () => {
  const screens = [
    ['화면이 사라짐', () => {}, () => false, 1],
    ['화면에 그리지 못함', () => {}, () => { throw new Error('그리기 실패') }, 1],
    ['다른 화면으로 이동', (gate) => gate.leave(), () => true, 0],
    ['로그인이 바뀜', () => store.set('moata-admin-token', 'token-2'), () => true, 0],
  ]
  for (const [why, depart, accept, offered] of screens) {
    restart()
    const gate = createGate(counter())
    const late = deferred()
    let save = () => late.promise
    let asked = 0
    serve(() => reply(200, support), () => save())
    await gate.enter('')
    const sending = gate.write('/cases', inquiry, () => {
      asked += 1
      return accept()
    })
    await until(() => posted().length === 1)
    depart(gate)
    late.resolve(reply(201, { case_id: 'case_1' }))
    await sending.catch(() => {})
    assert.equal(asked, offered, why)
    assert.equal(store.has(SLOT), true, why)

    save = () => reply(201, { case_id: 'case_1' })
    await gate.enter('')
    assert.equal(gate.read().open.receive, 'recover', why)
    assert.deepEqual(await take(gate, inquiry), { case_id: 'case_1' }, why)
    assert.deepEqual(posted(), ['key-1', 'key-1'], why)
    assert.equal(store.has(SLOT), false, why)
  }
})

test('같은 키로 복구를 보낸 뒤에는 처음 요청이 늦게 거절돼도 기록을 지우지 않는다', async () => {
  const newKey = counter()
  const late = deferred()
  let save = () => late.promise
  serve(() => reply(200, support), () => save())
  const old = createGate(newKey)
  await old.enter('')
  const sending = old.write('/cases', inquiry)
  await until(() => posted().length === 1)
  old.leave()
  const next = createGate(newKey)
  await next.enter('')
  save = offline
  await assert.rejects(next.write('/cases', inquiry), { status: 0 })
  late.resolve(reply(403, null))
  assert.equal(await sending, undefined)
  assert.equal(store.has(SLOT), true)
  await assert.rejects(next.write('/cases', inquiry), { status: 0 })
  assert.deepEqual(posted(), ['key-1', 'key-1', 'key-1'])
})

test('기록을 남기지 못하거나 내용을 검증하지 못하면 보내지 않는다', async () => {
  const gate = createGate(counter())
  serve(() => reply(200, support))
  await gate.enter('')
  const { setItem } = sessionStorage
  try {
    for (const broken of [() => { throw new Error('quota') }, () => {}]) {
      sessionStorage.setItem = broken
      await assert.rejects(gate.write('/cases', inquiry), { status: 0 })
    }
  } finally {
    sessionStorage.setItem = setItem
  }
  Object.defineProperty(globalThis.crypto, 'subtle', { value: undefined, configurable: true })
  try {
    await assert.rejects(gate.write('/cases', inquiry), { status: 0 })
  } finally {
    delete globalThis.crypto.subtle
  }
  assert.deepEqual(posted(), [])
  assert.equal(store.has(SLOT), false)
  assert.deepEqual(await gate.write('/cases', inquiry), { saved: true })
})

test('손상된 기록이나 결과 없이 사라진 기록이 있으면 그 운영자의 접수만 막는다', async () => {
  for (const text of ['{', 'null', '{}', '{"key":"k","check":"짧음","retried":false}']) {
    restart()
    store.set(SLOT, text)
    let me = support
    serve(() => reply(200, me))
    const gate = createGate(counter())
    await gate.enter('')
    assert.equal(gate.read().open.receive, 'blocked')
    assert.equal(await gate.write('/cases', inquiry), undefined)
    assert.deepEqual(posted(), [])
    me = { ...support, operator_id: 'op_other' }
    await gate.enter('')
    assert.deepEqual(await gate.write('/cases', inquiry), { saved: true })
  }

  restart()
  serve(() => reply(200, support), offline)
  const gate = createGate()
  await gate.enter('')
  await assert.rejects(gate.write('/cases', inquiry), { status: 0 })
  const text = store.get(SLOT)
  store.set(SLOT, JSON.stringify({ ...JSON.parse(text), check: '0'.repeat(64) }))
  await assert.rejects(gate.write('/cases', inquiry), DIFFERENT)
  store.delete(SLOT)
  assert.equal(await gate.write('/cases', inquiry), undefined)
  assert.equal(gate.read().open.receive, 'blocked')
  assert.equal(posted().length, 1)
})

test('문의를 쓸 권한이 없으면 대리 접수를 보내지 않는다', async () => {
  for (const permissions of [['CASE_READ'], ['CASE_WRITE']]) {
    const gate = createGate(counter())
    serve(() => reply(200, { ...support, permissions }))
    await gate.enter('')
    assert.equal(await gate.write('/cases', inquiry), undefined)
  }
  assert.deepEqual(posted(), [])
})

test('상세에서 버린 메모는 대리 접수를 막지 않고, 상세에 다녀와도 결과를 모르는 대리 접수는 남는다', async () => {
  const gate = createGate(counter())
  let me = support
  serve(() => reply(200, me), offline)
  await gate.enter('case_1')
  await assert.rejects(gate.write('/cases/case_1/notes', { note: '확인' }), { status: 0 })
  me = admin
  await gate.enter('')
  assert.match(gate.read().open.notice, FIRST)
  assert.equal(gate.read().open.receive, 'ready')

  await assert.rejects(gate.write('/cases', { a: 1 }), { status: 0 })
  me = support
  await gate.enter('case_1')
  await gate.enter('')
  assert.equal(gate.read().open.receive, 'recover')
})

const ANSWER = '비밀 답변'
const queued = { reply_id: 'reply_1', case_id: 'case_1', body: ANSWER, status: 'QUEUED', sent_at: null }
const replySlots = () => [...store.keys()].filter((name) => name.startsWith('moata-admin-reply:'))
const answerCase = (gate, body = ANSWER, accept = () => true, place = 'case_1') => gate.reply(place, body, accept)

const REPLY_SLOT = 'moata-admin-reply:op_me:case_1'
const REPLY_DIFFERENT = { status: 0, message: /이전 답변과 내용이 달라/ }
const REPLY_BROKEN = { status: 0, message: /손상되거나 사라져/ }

test('답변 응답을 잃으면 같은 화면과 새 화면 모두 다른 본문을 막고 같은 본문만 원래 키로 보내며, 화면이 받은 뒤에는 새 키를 쓴다', async () => {
  const newKey = counter()
  const gate = openGate(newKey)
  let save = offline
  serve(() => reply(200, support), () => save())
  await gate.enter('case_1')
  await assert.rejects(answerCase(gate), { status: 0 })
  assert.deepEqual(replySlots(), [REPLY_SLOT])
  const slot = JSON.parse(store.get(REPLY_SLOT))
  assert.deepEqual(Object.keys(slot).sort(), ['key', 'proof', 'retried'])
  assert.equal(slot.key, 'key-1')
  assert.equal(slot.retried, false)
  assert.equal(store.has(SLOT), false)
  assert.equal(gate.read().open.receive, 'ready')
  for (const [name, text] of store) assert.equal(`${name}${text}`.includes(ANSWER), false)

  save = () => reply(202, queued)
  await assert.rejects(answerCase(gate, '다른 답변'), REPLY_DIFFERENT)
  assert.equal(gate.read().checking, false)
  gate.leave()
  const next = openGate(newKey)
  await next.enter('case_1')
  await assert.rejects(answerCase(next, '다른 답변'), REPLY_DIFFERENT)
  assert.deepEqual(JSON.parse(store.get(REPLY_SLOT)), slot)
  assert.deepEqual(posted(), ['key-1'])
  const shown = []
  assert.deepEqual(await answerCase(next, ANSWER, (item) => shown.push(item) === 1), queued)
  assert.deepEqual(shown, [queued])
  assert.equal(replySlots().length, 0)
  await answerCase(next, '다른 답변')
  await answerCase(next)
  assert.deepEqual(posted(), ['key-1', 'key-1', 'key-2', 'key-3'])
  assert.deepEqual(calls.find((call) => call.method === 'POST'), {
    url: '/api/v1/admin/cases/case_1/replies', method: 'POST', key: 'key-1', token: 'Bearer token-1', body: { body: ANSWER },
  })
})

test('본문이 같아도 다른 문의나 다른 운영자의 답변에는 새 키를 쓴다', async () => {
  const gate = openGate(counter())
  let me = support
  serve(() => reply(200, me), offline)
  await gate.enter('case_1')
  await assert.rejects(answerCase(gate), { status: 0 })
  await gate.enter('case_2')
  await assert.rejects(answerCase(gate, ANSWER, () => true, 'case_2'), { status: 0 })
  me = { ...support, operator_id: 'op_other' }
  await gate.enter('case_1')
  await assert.rejects(answerCase(gate), { status: 0 })
  me = support
  await gate.enter('case_1')
  await assert.rejects(answerCase(gate), { status: 0 })
  assert.deepEqual(posted(), ['key-1', 'key-2', 'key-3', 'key-1'])
})

test('답변을 보낸 화면이 결과를 받지 못하면 자료를 전하지 않고 키를 남긴다', async () => {
  const screens = [
    ['다른 문의로 이동', (gate) => { gate.leave(); return gate.enter('case_2') }, () => true, 0],
    ['같은 문의로 다시 들어옴', (gate) => { gate.leave(); return gate.enter('case_1') }, () => true, 0],
    ['로그인이 바뀜', () => store.set('moata-admin-token', 'token-2'), () => true, 0],
    ['화면이 사라짐', () => {}, () => false, 1],
  ]
  for (const [why, depart, accept, offered] of screens) {
    restart()
    const gate = openGate(counter())
    const late = deferred()
    let save = () => late.promise
    let asked = 0
    serve(() => reply(200, support), () => save())
    await gate.enter('case_1')
    const sending = answerCase(gate, ANSWER, () => {
      asked += 1
      return accept()
    })
    await until(() => posted().length === 1)
    await depart(gate)
    late.resolve(reply(202, queued))
    assert.deepEqual(await sending, offered ? queued : undefined, why)
    assert.equal(asked, offered, why)
    assert.equal(replySlots().length, 1, why)

    save = () => reply(202, queued)
    await gate.enter('case_1')
    assert.deepEqual(await answerCase(gate), queued, why)
    assert.deepEqual(posted(), ['key-1', 'key-1'], why)
    assert.equal(replySlots().length, 0, why)
  }
})

test('처음 보낸 답변이 거절되면 키를 버리고, 결과를 몰랐던 답변은 거절돼도 키를 지킨다', async () => {
  for (const status of [400, 401, 403, 404, 409, 422]) {
    for (const lost of [false, true]) {
      restart()
      const gate = openGate(counter())
      let save = offline
      serve(() => reply(200, support), () => save())
      await gate.enter('case_1')
      if (lost) await assert.rejects(answerCase(gate), { status: 0 })
      save = () => reply(status, null)
      await assert.rejects(answerCase(gate), { status })
      assert.equal(replySlots().length, lost ? 1 : 0)
      save = () => reply(202, queued)
      if (lost) await assert.rejects(answerCase(gate, '다른 답변'), REPLY_DIFFERENT)
      assert.deepEqual(await answerCase(gate), queued)
      assert.deepEqual(posted(), lost ? ['key-1', 'key-1', 'key-1'] : ['key-1', 'key-2'])
    }
  }
})

test('같은 답변을 새 화면에서 다시 보낸 뒤에는 처음 요청이 늦게 거절돼도 키를 지킨다', async () => {
  const newKey = counter()
  const late = deferred()
  let save = () => late.promise
  serve(() => reply(200, support), () => save())
  const old = openGate(newKey)
  await old.enter('case_1')
  const sending = answerCase(old)
  await until(() => posted().length === 1)
  old.leave()
  const next = openGate(newKey)
  await next.enter('case_1')
  save = offline
  await assert.rejects(answerCase(next), { status: 0 })
  late.resolve(reply(403, null))
  assert.equal(await sending, undefined)
  await assert.rejects(answerCase(next), { status: 0 })
  assert.deepEqual(posted(), ['key-1', 'key-1', 'key-1'])
})

test('답변을 여러 번 눌러도 한 번만 보내고, 확인 중에 화면·로그인·역할이 바뀌면 보내지 않는다', async () => {
  const gate = openGate(counter())
  serve(() => reply(200, support), () => reply(202, queued))
  await gate.enter('case_1')
  assert.deepEqual(await Promise.all([1, 2, 3].map(() => answerCase(gate))), [queued, undefined, undefined])
  assert.deepEqual(posted(), ['key-1'])

  const changes = [
    (moving) => { moving.leave(); return support },
    () => { store.set('moata-admin-token', 'token-2'); return support },
    () => admin,
  ]
  for (const change of changes) {
    restart()
    const moving = openGate(counter())
    let me = () => support
    serve(() => reply(200, me()), () => reply(202, queued))
    await moving.enter('case_1')
    me = () => change(moving)
    assert.equal(await answerCase(moving), undefined)
    assert.deepEqual(posted(), [])
    assert.equal(replySlots().length, 0)
    if (!moving.read().open) { // 역할만 바뀌면 화면을 바로 다시 열며 알린다
      me = () => support
      await moving.enter('case_1')
    }
    assert.match(moving.read().open.notice, FIRST)
  }
})

test('열려 있는 문의가 아니거나 권한이 없으면 답변을 보내지 않는다', async () => {
  const gate = openGate(counter())
  serve(() => reply(200, support))
  await gate.enter('case_1')
  assert.equal(await answerCase(gate, ANSWER, () => true, 'case_2'), undefined)
  serve(() => reply(200, { ...support, permissions: ['CASE_READ'] }))
  await gate.enter('case_1')
  assert.equal(await answerCase(gate), undefined)
  assert.deepEqual(posted(), [])
})

test('답변 기록을 남기지 못하거나 지문을 만들지 못하거나 기록이 손상되면 보내지 않는다', async () => {
  const gate = openGate(counter())
  let save = offline
  serve(() => reply(200, support), () => save())
  await gate.enter('case_1')
  const { setItem } = sessionStorage
  try {
    for (const broken of [() => { throw new Error('quota') }, () => {}]) {
      sessionStorage.setItem = broken
      await assert.rejects(answerCase(gate), { status: 0, message: /접수하지 않았습니다/ })
    }
  } finally {
    sessionStorage.setItem = setItem
  }
  Object.defineProperty(globalThis.crypto, 'subtle', { value: undefined, configurable: true })
  try {
    await assert.rejects(answerCase(gate), { status: 0, message: /접수하지 않았습니다/ })
  } finally {
    delete globalThis.crypto.subtle
  }
  assert.deepEqual(posted(), [])

  await assert.rejects(answerCase(gate), { status: 0 })
  assert.equal(posted().length, 1)
  const text = store.get(REPLY_SLOT)
  save = () => reply(202, queued)
  const fresh = openGate(() => 'new-key')
  await fresh.enter('case_1')
  const broken = ['{', 'null', '{}', '{"key":"key-1","retried":false}', '{"key":"key-1","proof":"짧음","retried":false}', JSON.stringify({ ...JSON.parse(text), key: '' })]
  for (const damaged of broken) {
    store.set(REPLY_SLOT, damaged)
    for (const screen of [gate, fresh]) for (const body of [ANSWER, '다른 답변']) await assert.rejects(answerCase(screen, body), REPLY_BROKEN)
    assert.equal(store.get(REPLY_SLOT), damaged)
  }
  // 보낸 화면은 기록이 사라지거나 다른 키로 바뀐 것도 알아챈다
  store.set(REPLY_SLOT, JSON.stringify({ ...JSON.parse(text), key: 'other' }))
  await assert.rejects(answerCase(gate), REPLY_BROKEN)
  store.delete(REPLY_SLOT)
  for (const body of [ANSWER, '다른 답변']) await assert.rejects(answerCase(gate, body), REPLY_BROKEN)
  assert.equal(posted().length, 1)

  store.set(REPLY_SLOT, text)
  assert.deepEqual(await answerCase(gate), queued)
  const { key } = JSON.parse(text)
  assert.deepEqual(posted(), [key, key])
})

test('답변을 받은 뒤 기록을 지우지 못하면 다른 본문은 막고 같은 본문은 원래 키로만 보낸다', async () => {
  const gate = openGate(counter())
  serve(() => reply(200, support), () => reply(202, queued))
  await gate.enter('case_1')
  const { removeItem } = sessionStorage
  sessionStorage.removeItem = () => { throw new Error('denied') }
  try {
    assert.deepEqual(await answerCase(gate), queued)
  } finally {
    sessionStorage.removeItem = removeItem
  }
  assert.deepEqual(replySlots(), [REPLY_SLOT])
  await assert.rejects(answerCase(gate, '다른 답변'), REPLY_DIFFERENT)
  assert.deepEqual(await answerCase(gate), queued)
  assert.deepEqual(posted(), ['key-1', 'key-1'])
  assert.equal(replySlots().length, 0)
})

test('답변을 이어 접수해도 각 답변의 상태를 따로 지키고, 늦은 조회와 같은 답변의 재접수가 다른 상태를 덮지 않는다', async () => {
  const gate = openGate(counter())
  const [a, b] = [queued, { ...queued, reply_id: 'reply_2', body: '둘째 답변' }]
  const lateA = deferred()
  let made = a
  serve(() => reply(200, support), (url, init) => {
    if (init.method === 'POST') return reply(202, made)
    return url.endsWith('/reply_1') ? lateA.promise : reply(200, { reply_id: 'reply_2', status: 'FAILED', sent_at: null })
  })
  await gate.enter('case_1')
  let replies = []
  const accept = (item) => {
    replies = addReply(replies, item)
    return true
  }
  // 카드마다 createLatest를 하나씩 쓰는 화면처럼 조회한다
  const refresh = (id) => createLatest().run(() => gate.look(() => readReply('case_1', id)), ({ data }) => { replies = updateReply(replies, data) })

  await answerCase(gate, a.body, accept)
  const readingA = refresh('reply_1')
  made = b
  await answerCase(gate, b.body, accept)
  assert.deepEqual(replies, [a, b])
  await refresh('reply_2')
  assert.deepEqual(replies, [a, { ...b, status: 'FAILED' }])
  const sent = { status: 'SENT', sent_at: '2026-12-24T13:00:00Z' }
  lateA.resolve(reply(200, { reply_id: 'reply_1', ...sent }))
  await readingA
  const known = [{ ...a, ...sent }, { ...b, status: 'FAILED' }]
  assert.deepEqual(replies, known)

  // 멱등 재접수는 최초 결과(QUEUED)를 준다
  for (const again of [b, a]) assert.deepEqual(addReply(replies, again), known)
  assert.deepEqual(addReply(addReply([], b), a), [b, a])
  assert.deepEqual(updateReply(known, { reply_id: 'reply_9', status: 'SENT', sent_at: null }), known)
})

test('접수한 답변의 세 상태를 조회하고, 떠난 화면이나 바뀐 로그인의 응답은 전하지 않는다', async () => {
  const gate = openGate(counter())
  let read
  serve(() => reply(200, support), () => read())
  await gate.enter('case_1')
  const look = () => gate.look(() => readReply('case/1', 'reply/1'))
  for (const [status, sent_at] of [['QUEUED', null], ['SENT', '2026-12-24T13:00:00Z'], ['FAILED', null]]) {
    read = () => reply(200, { reply_id: 'reply/1', status, sent_at })
    assert.deepEqual(await look(), { reply_id: 'reply/1', status, sent_at })
  }
  assert.equal(calls.at(-1).url, '/api/v1/admin/cases/case%2F1/replies/reply%2F1')
  read = () => reply(404, null)
  await assert.rejects(look(), { status: 404 })

  const seen = []
  const latest = createLatest()
  const late = deferred()
  read = () => late.promise
  const leaving = latest.run(look, (result) => seen.push(result))
  latest.cancel()
  late.resolve(reply(200, queued))
  await leaving
  assert.deepEqual(seen, [])

  read = () => {
    store.set('moata-admin-token', 'token-2')
    return reply(200, queued)
  }
  await assert.rejects(look(), { status: 0, message: /로그인이 바뀌었습니다/ })
  read = refuse
  assert.equal(await look(), undefined)
  assert.deepEqual(gate.read(), { place: 'case_1', checking: false, error: '권한 없음' })
})

test('재진입 상태는 ID로 합치고 본문을 복원하지 않으며 보낸 답변은 카드에서 뺀다', () => {
  const first = { reply_id: 'reply_1', status: 'FAILED', sent_at: null }
  const second = { reply_id: 'reply_2', status: 'QUEUED', sent_at: null }
  const detail = { case_id: 'case_1', replies: [], reply_statuses: [first, { ...second, body: ANSWER }, first] }
  const restored = restoreReplies(detail, [])
  assert.deepEqual(restored, [first, second].map((item) => ({ ...item, case_id: 'case_1' })))
  assert.deepEqual(addReply(restored, queued), restored)
  assert.deepEqual(restoreReplies(detail, [queued])[0], { ...queued, ...first })
  const sent = { reply_id: 'reply_1', sent_at: '2026-12-29T12:00:00Z', status: 'SENT' }
  const known = updateReply(restored, sent)
  assert.deepEqual(updateReply(known, first), known)
  assert.deepEqual(restoreReplies({ ...detail, replies: [{ ...sent, body: ANSWER }] }, [queued]), [restored[1]])
  assert.deepEqual(restoreReplies({ case_id: 'case_2', replies: [] }, [queued]), [])
  assert.deepEqual(restoreReplies({ case_id: 'case_1', replies: [] }, [queued]), [queued])
})

test('미확정 키는 재진입 상세와 전용 GET의 SENT로 풀리지 않고 같은 본문의 명시 재시도만 받는다', async () => {
  const first = openGate(counter())
  serve(() => reply(200, support), offline)
  await first.enter('case_1')
  await assert.rejects(answerCase(first), { status: 0 })
  const saved = store.get(REPLY_SLOT)
  first.leave()
  const next = openGate(() => 'new-key')
  const status = { reply_id: queued.reply_id, status: 'QUEUED', sent_at: null }
  const sent = { ...status, status: 'SENT', sent_at: '2026-12-29T12:00:00Z' }
  let detail = { case_id: 'case_1', replies: [], reply_statuses: [status] }
  serve(() => reply(200, support), (url, init) => {
    if (init.method === 'POST') return reply(202, queued)
    if (url.endsWith('/events')) return reply(200, { items: [] })
    return reply(200, url.endsWith('/reply_1') ? sent : detail)
  })
  await next.enter('case_1')
  const load = () => next.look(() => readCase('case_1'), 'case_1')
  const [card] = restoreReplies((await load()).detail, [])
  assert.equal(card.body, undefined)
  assert.deepEqual(await next.look(() => readReply(card.case_id, card.reply_id), card.case_id), sent)
  detail = { ...detail, replies: [{ ...sent, body: ANSWER }], reply_statuses: [] }
  assert.deepEqual(restoreReplies((await load()).detail, [card]), [])
  assert.equal(store.get(REPLY_SLOT), saved)
  await assert.rejects(answerCase(next, '다른 본문'), REPLY_DIFFERENT)
  assert.deepEqual(posted(), ['key-1'])
  assert.deepEqual(await answerCase(next), queued)
  assert.deepEqual(posted(), ['key-1', 'key-1'])
  assert.equal(store.has(REPLY_SLOT), false)
})

/** 상세 화면(useCase)과 같은 함수로 상태를 바꾸고, 그 상태를 그렸을 때 답변이 보일 때만 받았다고 답한다. */
function openScreen(gate) {
  let now = { loading: true, replies: [] }
  const latest = createLatest()
  const load = () => latest.run(() => gate.look(() => readCase('case_1'), 'case_1'), (result) => { now = nextLoaded(now, result) })
  return {
    read: () => now,
    load,
    reload() {
      now = { ...nextLoading(now, false), replies: now.replies }
      return load()
    },
    send: (body) => answerCase(gate, body, (made) => {
      now = acceptReply(now, made)
      return isReplyShown(now, made.reply_id)
    }),
  }
}

test('PR #432 5086920726: 상세 조회가 실패한 화면에 늦게 온 202는 키를 지우지 않고, 답변이 그려진 화면에서 같은 본문을 다시 보내야 끝난다', async () => {
  const waiting = { reply_id: 'reply_1', status: 'QUEUED', sent_at: null }
  const sent = { reply_id: 'reply_1', body: ANSWER, sent_at: '2026-12-29T12:00:00Z' }
  const before = { case_id: 'case_1', original: '비밀 원문', replies: [], reply_statuses: [{ ...waiting, reply_id: 'reply_0' }] }
  const failed = { error: '메시지', loading: false, replies: [] }
  for (const recovered of [false, true]) {
    for (const merged of [false, true]) {
      const why = `자동 재조회 ${recovered ? '성공' : '실패 뒤 재진입'}, ${merged ? '보낸 답변에 합쳐짐' : '카드로 보임'}`
      restart()
      const newKey = counter()
      const late = deferred()
      let gate = openGate(newKey)
      let detail = () => reply(200, before)
      let post = () => late.promise
      serve(() => reply(200, support), (url, init) => {
        if (init.method === 'POST') return post(init)
        return url.endsWith('/events') ? reply(200, { items: [] }) : detail()
      })
      await gate.enter('case_1')
      let screen = openScreen(gate)
      await screen.load()
      const sending = screen.send(ANSWER)
      await until(() => posted().length === 1)

      // 이전 답변이 SENT로 확인돼 다시 조회한 상세가 실패한 뒤에 202가 온다
      detail = () => reply(500, null)
      await screen.reload()
      assert.deepEqual(screen.read(), failed, why)
      late.resolve(reply(202, queued))
      assert.deepEqual(await sending, queued, why)
      assert.equal(isReplyShown(screen.read(), 'reply_1'), false, why)
      assert.equal(JSON.parse(store.get(REPLY_SLOT)).key, 'key-1', why)

      const open = () => reply(200, merged ? { ...before, replies: [sent], reply_statuses: [] } : { ...before, reply_statuses: [waiting] })
      if (recovered) detail = open
      const reloading = screen.reload()
      assert.equal(isReplyShown(screen.read(), 'reply_1'), false, why) // 다시 불러오는 동안에도 그려지지 않는다
      await reloading
      if (!recovered) {
        assert.deepEqual(screen.read(), failed, why)
        detail = open
        gate.leave()
        gate = openGate(newKey)
        await gate.enter('case_1')
        screen = openScreen(gate)
        await screen.load()
      }
      assert.equal(isReplyShown(screen.read(), 'reply_1'), true, why)
      assert.equal(JSON.parse(store.get(REPLY_SLOT)).key, 'key-1', why)

      // 서버처럼 같은 키에는 이미 보냈어도 최초 접수 결과(QUEUED)를 준다
      const next = { ...queued, reply_id: 'reply_2', body: '다른 답변' }
      post = (init) => reply(202, init.headers['Idempotency-Key'] === 'key-1' ? queued : next)
      await assert.rejects(screen.send(next.body), REPLY_DIFFERENT, why)
      assert.deepEqual(posted(), ['key-1'], why)
      assert.deepEqual(await screen.send(ANSWER), queued, why)
      assert.deepEqual(posted(), ['key-1', 'key-1'], why)
      assert.equal(store.has(REPLY_SLOT), false, why)
      assert.equal(screen.read().replies.filter((item) => item.reply_id === 'reply_1').length, merged ? 0 : 1, why)

      assert.deepEqual(await screen.send(next.body), next, why)
      assert.deepEqual(posted(), ['key-1', 'key-1', 'key-2'], why)
      assert.equal(isReplyShown(screen.read(), 'reply_2'), true, why)
      assert.equal(store.has(REPLY_SLOT), false, why)
    }
  }
})

test('문의 재방문·운영자 교체·토큰 변경·권한 회수 뒤 이전 상세와 답변의 지연 응답을 폐기한다', async () => {
  for (const change of ['visit', 'operator', 'token', 'denied']) {
    restart()
    const gate = openGate(counter())
    const late = deferred()
    let me = support
    serve(() => reply(200, me), (url) => url.endsWith('/events') ? reply(200, { items: [] }) : late.promise.then(() => reply(200, queued)))
    await gate.enter('case_1')
    const look = (job) => gate.look(job, 'case_1')
    const detail = look(() => readCase('case_1'))
    const status = look(() => readReply('case_1', 'reply_1'))
    if (change === 'token') store.set('moata-admin-token', 'token-2')
    else if (change === 'denied') await look(() => Promise.reject(new ApiError(403, '권한 없음')))
    else {
      gate.leave()
      if (change === 'operator') me = { ...support, operator_id: 'op_next' }
      await gate.enter('case_1')
    }
    late.resolve()
    assert.deepEqual(await Promise.all([detail, status]), [undefined, undefined], change)
    if (change === 'token' || change === 'denied') assert.equal(gate.read().open, undefined)
    else assert.equal(gate.read().open.operator.operator_id, me.operator_id)
    assert.equal(await gate.look(() => assert.fail('다른 문의를 조회함'), 'case_2'), undefined)
  }
})

test('잘못 연결된 문의와 답변 결과는 표시하지 않고 미확정 키를 지킨다', async () => {
  const gate = openGate(counter())
  serve(() => reply(200, support), () => reply(200, { ...queued, case_id: 'case_2', reply_id: 'wrong' }))
  await gate.enter('case_1')
  await assert.rejects(readCase('case_1'), /문의 번호/)
  await assert.rejects(readReply('case_1', 'reply_1'), /답변 번호/)
  await assert.rejects(answerCase(gate, ANSWER, () => assert.fail('다른 문의의 답변')), /접수 결과/)
  assert.equal(JSON.parse(store.get(REPLY_SLOT)).key, 'key-1')
})

test('상태와 담당자에 맞는 작업만 보인다', () => {
  const me = { operator_id: 'op_me', permissions: ['CASE_READ', 'CASE_WRITE'] }
  const shown = (status, assignee_id, operator = me) => Object.entries(actionsFor({ status, assignee_id }, operator)).filter(([, on]) => on).map(([name]) => name)
  assert.deepEqual(shown('RECEIVED', null), ['assign'])
  assert.deepEqual(shown('IN_PROGRESS', 'op_me'), ['transfer', 'note', 'resolve', 'reply'])
  assert.deepEqual(shown('IN_PROGRESS', 'op_other'), ['takeOver'])
  assert.deepEqual(shown('RESOLVED', 'op_me'), ['reopen', 'reply'])
  assert.deepEqual(shown('RESOLVED', 'op_other'), [])
  const reader = { operator_id: 'op_me', permissions: ['CASE_READ'] }
  for (const [status, assignee] of [['RECEIVED', null], ['IN_PROGRESS', 'op_me'], ['RESOLVED', 'op_me']]) assert.deepEqual(shown(status, assignee, reader), [])
})
