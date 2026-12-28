// 실행: node --test tests/cases.test.mjs (Node 24, web 폴더)
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'

const store = new Map([['moata-admin-token', 'token-1']])
globalThis.sessionStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: (k) => store.delete(k) }
globalThis.window = new EventTarget()

const { accessOf, actionsFor, casePath, createGate, createLatest, createSender, isStale, messageOf, nextLoading, nextSearch, readCase, readCases } = await import('../src/api/cases.ts')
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
  store.set('moata-admin-token', 'token-1')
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

async function until(ready) {
  for (let i = 0; i < 100 && !ready(); i++) await new Promise((next) => setImmediate(next))
  assert.ok(ready())
}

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

test('보내는 중에 역할이 바뀌어 다시 들어오면 이전 요청의 늦은 응답은 전하지 않고 끝났다는 것만 알린다', async () => {
  const gate = createGate(counter())
  const late = deferred()
  let me = support
  serve(() => reply(200, me), () => late.promise)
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
  assert.match(now.open.notice, FIRST)
  assert.equal(now.open.draining, true)
  late.resolve(reply(201, { case_id: 'case_1' }))
  assert.equal(await sending, undefined)
  assert.deepEqual(gate.read(), { ...now, open: { ...now.open, draining: false, round: now.open.round + 1 } })
  assert.equal(now.open.sender.isBusy(), false)
})

test('P1-1: 버린 대리 접수가 진행 중이면 목록이 0건이어도 확인하거나 다시 접수하지 못하고, 끝난 뒤 새로 조회해 확인해야 접수한다', async () => {
  const endings = [() => reply(201, { case_id: 'case_1' }), () => reply(500, null), () => reply(403, null), offline]
  for (const lose of [() => reply(200, admin), offline]) {
    for (const end of endings) {
      calls = []
      const gate = createGate(counter())
      const late = deferred()
      let me = () => reply(200, support)
      let save = () => late.promise.then((finish) => finish())
      let items = []
      serve(() => me(), (_, init) => (init.method === 'GET' ? reply(200, { items, page: 1, size: 100, total_count: items.length }) : save()))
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
      gate.confirm()
      assert.equal(gate.read().open.mustCheck, true)
      assert.equal(await receive(), undefined)
      assert.deepEqual(posted(), ['key-1'])

      items = [{ case_id: 'case_1' }]
      save = () => reply(201, { saved: true })
      late.resolve(end)
      assert.equal(await first, undefined)
      assert.equal(gate.read().open.draining, false)
      assert.equal(gate.read().open.round, round + 1)
      assert.equal(gate.read().open.mustCheck, true)
      assert.equal(await receive(), undefined)
      assert.deepEqual(posted(), ['key-1'])

      assert.equal((await list()).total_count, 1)
      gate.confirm()
      assert.deepEqual(await receive(), { saved: true })
      assert.deepEqual(posted(), ['key-1', 'key-2'])
    }
  }
})

const reviewer = { ...support, role: 'DRIVER_REVIEWER', permissions: ['DRIVER_READ', 'DRIVER_REVIEW'] }
const refuse = () => reply(403, null, '권한 없음')
const settled = () => new Promise((next) => setTimeout(next, 5))

test('P1-2: 응답을 잃은 뒤 문의 조회가 403이면 화면과 키를 바로 버리고, 권한을 되찾아 확인해야 새 키로 접수한다', async () => {
  const lookups = [
    ['', () => readCases('box=ALL&kind=LOST&page=1'), refuse],
    ['', () => readCases('box=OPEN&page=2'), refuse],
    ['', () => readCases('box=OPEN&size=100'), refuse],
    ['case_1', () => readCase('case_1'), refuse],
    ['case_1', () => readCase('case_1'), (url) => (url.endsWith('/events') ? reply(200, { items: [] }) : refuse())],
    ['case_1', () => readCase('case_1'), (url) => (url.endsWith('/events') ? settled().then(refuse) : reply(500, null))],
  ]
  for (const [place, job, forbid] of lookups) {
    calls = []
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
    gate.confirm()
    await settled()
    assert.equal(calls.length, asked)

    me = support
    save = () => reply(201, { saved: true })
    await gate.enter('')
    assert.notEqual(gate.read().open.sender, old)
    assert.match(gate.read().open.notice, FIRST)
    assert.equal(gate.read().open.mustCheck, true)
    assert.equal(await receive(), undefined)
    assert.deepEqual(posted(), ['key-1'])
    gate.confirm()
    assert.deepEqual(await receive(), { saved: true })
    assert.deepEqual(posted(), ['key-1', 'key-2'])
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
  assert.equal(gate.read().open.mustCheck, false)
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
  await list()
  slow.resolve(reply(200, support))
  assert.equal(await waiting, undefined)
  assert.equal(gate.read().error, '권한 없음')
  assert.deepEqual(posted(), [])

  me = () => reply(200, support)
  await gate.enter('')
  assert.equal(gate.read().open.mustCheck, true)
  gate.confirm()
  const sending = receive()
  await until(() => posted().length === 1)
  await list()
  await gate.enter('')
  assert.equal(gate.read().open.draining, true)
  gate.confirm()
  assert.equal(await receive(), undefined)
  late.resolve(reply(201, { saved: true }))
  assert.equal(await sending, undefined)
  assert.equal(gate.read().open.draining, false)
  assert.equal(gate.read().open.mustCheck, true)
  assert.deepEqual(posted(), ['key-1'])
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

test('로그아웃하고 다른 운영자가 들어오면 이전 키도 이전 요청 안내도 넘기지 않는다', async () => {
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
  await assert.rejects(gate.write('/cases', { a: 1 }), { status: 0 })
  assert.deepEqual(posted(), ['key-1', 'key-2'])
})

test('문의 화면을 아주 떠나면 늦게 끝난 확인이 보내지 않고, 새 화면은 이전 키를 모른다', async () => {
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
  assert.equal(next.read().open.mustCheck, false)
  await assert.rejects(next.write('/cases', { a: 1 }), { status: 0 })
  assert.deepEqual(posted(), ['key-1', 'key-2'])
})

test('권한이 바뀌거나 확인에 실패해 대리 접수를 버리면, 상세에 다녀와도 목록에서 확인할 때까지 다시 접수하지 못한다', async () => {
  for (const [changed, again] of [[() => reply(200, admin), admin], [offline, support], [() => reply(500, null), support]]) {
    calls = []
    const gate = createGate(counter())
    let me = () => reply(200, support)
    let save = offline
    serve(() => me(), () => save())
    const receive = () => gate.write('/cases', { a: 1 })
    await gate.enter('')
    assert.equal(gate.read().open.mustCheck, false)
    await assert.rejects(receive(), { status: 0 })
    me = changed
    save = () => reply(201, { saved: true })
    assert.equal(await receive(), undefined)
    me = () => reply(200, again)
    for (const place of ['', 'case_1', '']) {
      gate.leave()
      await gate.enter(place)
      assert.equal(gate.read().open.mustCheck, place === '')
      if (!place) assert.match(gate.read().open.notice, FIRST)
    }
    assert.equal(await receive(), undefined)
    assert.deepEqual(posted(), ['key-1'])

    gate.confirm()
    assert.equal(gate.read().open.mustCheck, false)
    assert.equal(gate.read().open.notice, undefined)
    assert.deepEqual(posted(), ['key-1'])
    assert.deepEqual(await receive(), { saved: true })
    assert.deepEqual(posted(), ['key-1', 'key-2'])
    gate.leave()
    await gate.enter('')
    assert.equal(gate.read().open.mustCheck, false)
  }
})

test('상세에서 버린 메모는 대리 접수를 막지 않고, 상세에서는 confirm이 대리 접수 확인을 대신하지 않는다', async () => {
  const gate = createGate(counter())
  let me = support
  serve(() => reply(200, me), offline)
  await gate.enter('case_1')
  await assert.rejects(gate.write('/cases/case_1/notes', { note: '확인' }), { status: 0 })
  me = admin
  await gate.enter('')
  assert.match(gate.read().open.notice, FIRST)
  assert.equal(gate.read().open.mustCheck, false)

  await assert.rejects(gate.write('/cases', { a: 1 }), { status: 0 })
  me = support
  await gate.enter('case_1')
  gate.confirm()
  await gate.enter('')
  assert.equal(gate.read().open.mustCheck, true)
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
