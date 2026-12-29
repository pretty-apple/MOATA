import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'

const store = new Map()
globalThis.sessionStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: (k) => store.delete(k) }
globalThis.window = new EventTarget()

const { actionsFor, createGuard, createLinkKeys, endNotice, findTripId, handoverOf, koreaNow, linkNotice, outcomeOf, partnerOf, readTripItems, selectionOf } = await import('../src/api/lost-items.ts')
const { label, lostItem } = await import('../src/labels.ts')

const ALL = ['CASE_READ', 'CASE_WRITE', 'TRIP_READ']
const me = (more = {}) => ({ operator_id: 'op_1', display_name: '이하늘', role: 'ADMIN', permissions: ALL, expires_at: '2027-01-01T00:00:00Z', ...more })
const item = (id, kind, more = {}) => ({
  item_id: id, case_id: `case_${id}`, case_no: `${kind[0]}-${id}`, kind, trip_id: 'trip_1', item_name: '우산', features: null, location: null, occurred_at: null, status: 'UNMATCHED', pair_id: null, ...more,
})
const paired = (pair_id, status = 'MATCHED') => ({ pair_id, status })
const LOST = item('1', 'LOST')
const FOUND = item('2', 'FOUND')
const linked = (pair, status) => [item('1', 'LOST', paired(pair, status)), item('2', 'FOUND', paired(pair, status))]

let calls
let answers
const reply = (status, data, message = '메시지') => new Response(JSON.stringify({ data, message }), { status })

beforeEach(() => {
  store.clear()
  store.set('moata-admin-token', 'token-1')
  calls = []
  answers = { '/auth/me': () => reply(200, me()) }
  globalThis.fetch = async (url, init) => {
    const path = url.replace('/api/v1/admin', '')
    calls.push({ path, method: init.method, key: init.headers['Idempotency-Key'], body: init.body && JSON.parse(init.body) })
    return (answers[path] ?? answers[path.split('?')[0]])(path)
  }
})
const posts = () => calls.filter((call) => call.method === 'POST')
const counter = () => {
  let n = 0
  return () => `key-${++n}`
}

test('운행 번호가 똑같은 운행만 찾는다', async () => {
  const trips = [{ trip_id: 'trip_b', trip_no: 'T-2391' }, { trip_id: 'trip_a', trip_no: 'T-0239' }]
  answers['/trips'] = () => reply(200, { items: trips, total_count: 2 })
  assert.equal(await findTripId('T-239'), 'trip_a')
  assert.equal(await findTripId(' t-2391 '), 'trip_b')
  trips.pop()
  assert.equal(await findTripId('T-239'), null)
  assert.match(calls[0].path, /^\/trips\?keyword=T-0239&/)
})

test('운행 ID는 찾지 않고 그대로 쓴다', async () => {
  assert.equal(await findTripId(' trip_9f '), 'trip_9f')
  assert.equal(calls.length, 0)
})

test('100건을 넘으면 끝까지 읽어 101번째 상대도 찾고, 겹친 물품은 한 번만 둔다', async () => {
  const first = [item('1', 'LOST', paired('par_1')), ...Array.from({ length: 99 }, (_, i) => item(`x${i}`, 'LOST'))]
  answers['/lost-items'] = (path) => reply(200, { items: path.includes('page=1') ? first : [first[99], item('2', 'FOUND', paired('par_1'))], total_count: 101 })
  const items = await readTripItems('trip_1')
  assert.equal(items.length, 101)
  assert.equal(partnerOf(items, items[0]).item_id, '2')
  assert.deepEqual(calls.map((call) => call.path), ['/lost-items?trip_id=trip_1&size=100&page=1', '/lost-items?trip_id=trip_1&size=100&page=2'])
})

test('중간 쪽을 읽지 못하면 일부만 주지 않고 실패한다', async () => {
  answers['/lost-items'] = (path) => (path.includes('page=1') ? reply(200, { items: [LOST], total_count: 101 }) : reply(500, null, '서버 오류'))
  await assert.rejects(readTripItems('trip_1'), { message: '서버 오류' })
})

test('짝은 같은 연결과 같은 상태의 반대 신고뿐이다', () => {
  const [lost, found] = linked('par_1')
  assert.equal(partnerOf([lost, found], lost), found)
  assert.equal(partnerOf([lost, item('3', 'FOUND', paired('par_2'))], lost), null)
  assert.equal(partnerOf([lost, { ...found, status: 'HANDED_OVER' }], lost), null)
  assert.equal(partnerOf([LOST, FOUND], LOST), null)
})

test('연결된 물품을 고르면 상대를 함께 고르고, 연결 전이면 다른 쪽의 연결된 물품을 놓는다', () => {
  const [lost, found] = linked('par_1')
  const items = [lost, found, item('3', 'LOST'), item('4', 'FOUND')]
  assert.deepEqual(selectionOf(items, found, {}), { LOST: '1', FOUND: '2' })
  assert.deepEqual(selectionOf(items, items[2], { LOST: '1', FOUND: '2' }), { LOST: '3' })
  assert.deepEqual(selectionOf(items, items[3], { LOST: '3' }), { LOST: '3', FOUND: '4' })
  assert.deepEqual(selectionOf([lost, items[3]], lost, { FOUND: '4' }), { LOST: '1' })
})

test('할 수 있는 작업은 상태, 운행, 권한이 정한다', () => {
  const none = { link: false, end: false }
  assert.deepEqual(actionsFor(LOST, FOUND, me()), { link: true, end: false })
  assert.deepEqual(actionsFor(LOST, undefined, me()), none)
  assert.deepEqual(actionsFor({ ...LOST, trip_id: null }, { ...FOUND, trip_id: null }, me()), none)
  assert.deepEqual(actionsFor(LOST, { ...FOUND, trip_id: 'trip_2' }, me()), none)
  assert.deepEqual(actionsFor(LOST, linked('par_1')[1], me()), none)
  assert.deepEqual(actionsFor(...linked('par_1'), me()), { link: false, end: true })
  assert.deepEqual(actionsFor(...linked('par_1', 'HANDED_OVER'), me()), none)
  assert.deepEqual(actionsFor(linked('par_1')[0], linked('par_2')[1], me()), none)
  for (const items of [[LOST, FOUND], linked('par_1')]) assert.deepEqual(actionsFor(...items, me({ permissions: ['CASE_READ'] })), none)
})

const BODY = { lost_case_id: 'case_1', found_case_id: 'case_2', reason: '스티커가 같음' }

const OTHER = { ...BODY, reason: '위치가 같음' }

test('결과를 모르는 연결은 내용별로 처음 키를 지킨다', () => {
  const keys = createLinkKeys(counter())
  assert.equal(keys.keyFor('op_1', BODY), 'key-1')
  keys.ended('op_1', BODY, 'unknown')
  assert.equal(keys.keyFor('op_1', OTHER), 'key-2')
  keys.ended('op_1', OTHER, 'unknown')
  assert.equal(keys.keyFor('op_1', { ...BODY }), 'key-1')
  keys.ended('op_1', BODY, 'refused')
  assert.equal(keys.keyFor('op_1', BODY), 'key-1')
  assert.equal(keys.keyFor('op_1', OTHER), 'key-2')
  assert.equal(keys.keyFor('op_2', BODY), 'key-3')
})

test('A를 놓치고 B를 보낸 뒤 A로 돌아오면 서버에 처음 A의 키가 간다', async () => {
  const keys = createLinkKeys(counter())
  const guard = await opened()
  const link = async (body) => keys.ended('op_1', body, (await guard.post('/lost-item-pairs', body, () => keys.keyFor('op_1', body))).kind)
  answers['/lost-item-pairs'] = () => { throw new TypeError('끊김') }
  await link(BODY)
  await link(OTHER)
  answers['/lost-item-pairs'] = () => reply(201, { pair_id: 'par_1' })
  await link(BODY)
  await link(BODY)
  assert.deepEqual(posts().map((call) => call.key), ['key-1', 'key-2', 'key-1', 'key-3'])
})

test('처음 보낸 연결이 거절되면 다음에는 새 키를 쓴다', () => {
  const keys = createLinkKeys(counter())
  keys.keyFor('op_1', BODY)
  keys.ended('op_1', BODY, 'refused')
  assert.equal(keys.keyFor('op_1', BODY), 'key-2')
})

test('연결하고 해제한 뒤 같은 내용으로 다시 연결하면 새 키를 쓴다', () => {
  const keys = createLinkKeys(counter())
  keys.keyFor('op_1', BODY)
  keys.ended('op_1', BODY, 'done')
  assert.equal(keys.keyFor('op_1', BODY), 'key-2')
  keys.ended('op_1', BODY, 'unknown')
  keys.observe([LOST, FOUND])
  keys.observe([linked('par_1')[0], linked('par_2')[1]])
  assert.equal(keys.keyFor('op_1', BODY), 'key-2')
  keys.observe(linked('par_1'))
  assert.equal(keys.keyFor('op_1', BODY), 'key-3')
})

test('해제와 인계의 응답이 끊기면 다시 읽은 상태를 네 가지로 나눈다', () => {
  const of = (items) => outcomeOf('par_1', ['1', '2'], items)
  assert.equal(of(linked('par_1', 'HANDED_OVER')), 'HANDED_OVER')
  assert.equal(of([LOST, FOUND]), 'UNLINKED')
  assert.equal(of(linked('par_2')), 'UNLINKED')
  assert.equal(of(linked('par_1')), 'MATCHED')
  assert.equal(of(undefined), 'UNKNOWN')
  assert.equal(of([linked('par_1')[0], FOUND]), 'UNKNOWN')
  assert.equal(of([linked('par_1')[0], linked('par_1', 'HANDED_OVER')[1]]), 'UNKNOWN')
  assert.equal(of([LOST]), 'UNKNOWN')
})

test('끊긴 해제와 인계는 지금 상태만 알리고, 모르거나 아직 연결됐으면 다시 읽게 한다', () => {
  const unknown = { kind: 'unknown' }
  const of = (items) => endNotice('unlink', unknown, 'par_1', ['1', '2'], items)
  assert.deepEqual([of(linked('par_1', 'HANDED_OVER')).text, of([LOST, FOUND]).text], ['인계 완료된 상태입니다.', '이전 연결은 해제된 상태입니다.'])
  assert.deepEqual([of([LOST, FOUND]).again, of(linked('par_1')).again, of(undefined).again], [undefined, 'read', 'read'])
  assert.equal(of(linked('par_1')).text, '아직 연결된 상태입니다. 요청이 늦게 처리될 수 있으니 다시 확인해 주세요.')
  assert.equal(of(undefined).text, '처리 결과를 확인하지 못했습니다.')
  assert.equal(endNotice('handover', { kind: 'refused', status: 409, message: '연결된 건만 인계할 수 있습니다.' }, 'par_1', ['1', '2'], [LOST, FOUND]).text, '연결된 건만 인계할 수 있습니다.')
})

test('연결 결과는 다시 읽은 상태로 알리고, 결과를 모를 때만 다시 보낼 수 있다', () => {
  const of = (kind, items) => linkNotice({ kind }, ['1', '2'], items)
  assert.deepEqual([of('done', linked('par_1')).tone, of('done', [LOST, FOUND]).tone], ['ok', 'warn'])
  assert.match(of('done', [LOST, FOUND]).text, /지금은 연결 전/)
  assert.equal(of('unknown', [LOST, FOUND]).again, 'link')
  assert.equal(of('unknown', undefined).again, 'link')
  assert.equal(of('unknown', linked('par_1')).again, undefined)
  assert.match(of('unknown', [linked('par_9')[0], FOUND]).text, /다른 신고와 연결/)
})

const NOW = Date.parse('2026-12-29T05:30:20Z')

test('본인 확인, 인계 방법, 지난 시각이 모두 있어야 인계를 보낸다', () => {
  const form = { checked: true, method: ' 유실물 센터 방문 수령 ', at: '2026-12-29T14:30' }
  assert.deepEqual(handoverOf(form, NOW), { body: { is_identity_checked: true, method: '유실물 센터 방문 수령', handed_over_at: '2026-12-29T05:30:00.000Z' } })
  for (const wrong of [{ checked: false }, { method: '  ' }, { method: '가'.repeat(501) }, { at: '2026-12-29T14:31' }, { at: '' }]) {
    const { body, problem } = handoverOf({ ...form, ...wrong }, NOW)
    assert.equal(body, undefined)
    assert.ok(problem)
  }
})

test('인계 시각은 한국 시각의 지금으로 채우고, 그대로 보낼 수 있다', () => {
  assert.equal(koreaNow(NOW), '2026-12-29T14:30')
  assert.ok(handoverOf({ checked: true, method: '방문', at: koreaNow(NOW) }, NOW).body)
})

async function opened() {
  const guard = createGuard()
  await guard.enter()
  return guard
}

test('보내기 직전에 권한을 확인하고 키를 붙여 보낸다', async () => {
  answers['/lost-item-pairs'] = () => reply(201, { pair_id: 'par_1' })
  const guard = await opened()
  assert.deepEqual(await guard.post('/lost-item-pairs', BODY, () => 'key-1'), { kind: 'done' })
  assert.deepEqual(calls.map((call) => call.path), ['/auth/me', '/auth/me', '/lost-item-pairs'])
  assert.deepEqual([posts()[0].key, posts()[0].body], ['key-1', BODY])
})

test('쓰기 권한이 없어졌으면 보내지 않고 조회만 남긴다', async () => {
  const guard = await opened()
  answers['/auth/me'] = () => reply(200, me({ permissions: ['CASE_READ'] }))
  assert.equal((await guard.post('/lost-item-pairs', BODY)).kind, 'blocked')
  assert.equal(posts().length, 0)
  assert.deepEqual(guard.read().operator.permissions, ['CASE_READ'])
})

test('조회 권한이 없어졌거나 운영자나 로그인이 바뀌었으면 보내지 않고 화면을 닫는다', async () => {
  for (const change of [
    () => (answers['/auth/me'] = () => reply(200, me({ permissions: [] }))),
    () => (answers['/auth/me'] = () => reply(200, me({ operator_id: 'op_2' }))),
    () => (answers['/auth/me'] = () => { store.set('moata-admin-token', 'token-2'); return reply(200, me()) }),
  ]) {
    answers['/auth/me'] = () => reply(200, me())
    const guard = await opened()
    change()
    assert.equal((await guard.post('/lost-item-pairs', BODY)).kind, 'gone')
    assert.equal(posts().length, 0)
    assert.equal(guard.read().operator, undefined)
    assert.ok(guard.read().error)
  }
})

test('권한을 확인하지 못하면 보내지 않고 입력은 지킨다', async () => {
  const guard = await opened()
  answers['/auth/me'] = () => { throw new TypeError('끊김') }
  assert.equal((await guard.post('/lost-item-pairs', BODY)).kind, 'blocked')
  assert.equal(posts().length, 0)
  assert.ok(guard.read().operator)
})

test('확인하는 사이 화면을 떠나면 보내지 않는다', async () => {
  const guard = await opened()
  const sending = guard.post('/lost-item-pairs', BODY)
  guard.leave()
  assert.equal((await sending).kind, 'gone')
  assert.equal(posts().length, 0)
})

test('거절과 알 수 없는 결과를 구분하고, 보내는 중에는 겹쳐 보내지 않는다', async () => {
  const guard = await opened()
  answers['/lost-item-pairs'] = () => reply(409, null, '이미 연결된 접수입니다.')
  const [first, second] = await Promise.all([guard.post('/lost-item-pairs', BODY), guard.post('/lost-item-pairs', BODY)])
  assert.deepEqual([first, second.kind], [{ kind: 'refused', status: 409, message: '이미 연결된 접수입니다.' }, 'gone'])
  for (const lose of [() => reply(500, null), () => { throw new TypeError('끊김') }]) {
    answers['/lost-item-pairs'] = lose
    assert.deepEqual(await guard.post('/lost-item-pairs', BODY), { kind: 'unknown' })
  }
})

test('조회가 거부되면 화면을 닫고, 떠난 뒤 온 답은 버린다', async () => {
  const guard = await opened()
  answers['/lost-items'] = () => reply(403, null, '이 작업을 할 권한이 없습니다.')
  assert.equal(await guard.look(() => readTripItems('trip_1')), undefined)
  assert.equal(guard.read().operator, undefined)
  await guard.enter()
  answers['/lost-items'] = () => reply(200, { items: [LOST], total_count: 1 })
  const looking = guard.look(() => readTripItems('trip_1'))
  guard.leave()
  assert.equal(await looking, undefined)
})

test('조회 권한이 없어진 것을 확인하면 메뉴도 지우게 알린다', async () => {
  let denied = 0
  const count = () => { denied += 1 }
  window.addEventListener('moata-lost-items-denied', count)
  const guard = await opened()
  answers['/lost-item-pairs'] = () => reply(403, null)
  await guard.post('/lost-item-pairs', BODY)
  assert.equal(denied, 0)
  answers['/auth/me'] = () => reply(200, me({ permissions: ['TRIP_READ'] }))
  assert.equal((await guard.post('/lost-item-pairs', BODY)).kind, 'gone')
  assert.equal(denied, 1)
  answers['/lost-items'] = () => reply(403, null)
  await assert.rejects(readTripItems('trip_1'))
  assert.equal(denied, 2)
  answers['/lost-items'] = () => { store.set('moata-admin-token', 'token-2'); return reply(403, null) }
  await assert.rejects(readTripItems('trip_1'))
  assert.equal(denied, 2)
  window.removeEventListener('moata-lost-items-denied', count)
})

test('분실물 상태 이름만 따로 쓰고 합승과 호출의 이름은 그대로다', () => {
  assert.deepEqual(['UNMATCHED', 'MATCHED', 'HANDED_OVER'].map(lostItem), ['연결 전', '연결됨', '인계 완료'])
  assert.deepEqual(['UNMATCHED', 'MATCHED'].map(label), ['미배차', '합승 확정'])
  for (const code of ['LOST_ITEM_LINK', 'LOST_ITEM_UNLINK', 'LOST_ITEM_HANDOVER', 'LOST_ITEM_PAIR']) assert.notEqual(label(code), code)
})
