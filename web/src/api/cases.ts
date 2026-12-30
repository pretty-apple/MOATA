import { ApiError, getToken, hasToken, request, type Operator } from './client.ts'

export type CaseItem = {
  case_id: string; case_no: string; kind: string; category: string; summary: string
  reporter_type: 'CUSTOMER' | 'DRIVER'; reporter_id: string; assignee_id: string | null
  priority: string; status: 'RECEIVED' | 'IN_PROGRESS' | 'RESOLVED'; version: number; created_at: string
}
export type CaseDetail = CaseItem & {
  original: string
  reported_plate_number: string | null
  links: { link_id: string; type: string; target_id: string }[]
  replies: { reply_id: string; body: string; sent_at: string | null }[]
  reply_statuses?: ReplyStatus[]
  resolution: { evidence: string; result: string; resolved_at: string } | null
}
export type CaseEvent = { entry_id: string; type: string; operator_id: string; note: string | null; previous_entry_id: string | null; occurred_at: string }
export type LoadedCase = { detail: CaseDetail; events: CaseEvent[] }
export type ReplyStatus = { reply_id: string; status: 'QUEUED' | 'SENT' | 'FAILED'; sent_at: string | null }
export type Reply = ReplyStatus & { case_id: string; body: string }
export type ReplyCardData = ReplyStatus & { case_id: string; body?: string }
export type Result<T> = { data: T; error?: undefined } | { data?: undefined; error: string }

export const casePath = (id: string) => `/cases/${encodeURIComponent(id)}`
export const messageOf = (e: unknown) => (e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')

/** 다른 사람이 먼저 바꿨거나 담당이 옮겨 간 실패. 화면이 낡았으므로 다시 불러온다. */
export const isStale = (e: unknown) => e instanceof ApiError && [403, 404, 409].includes(e.status)

const isForbidden = (e: unknown) => e instanceof ApiError && e.status === 403

/** 상세와 이력을 함께 읽는다. 다른 실패가 먼저 와도 둘 중 하나가 권한 거부(403)면 그것을 알린다. */
export async function readCase(id: string): Promise<LoadedCase> {
  const token = getToken()
  const jobs = [
    request<CaseDetail>('GET', casePath(id)),
    request<{ items: CaseEvent[] }>('GET', `${casePath(id)}/events`),
  ] as const
  try {
    const [detail, events] = await Promise.all(jobs)
    if (getToken() !== token) throw new ApiError(0, CHANGED)
    if (detail.case_id !== id) throw new ApiError(0, '문의 번호가 일치하지 않습니다.')
    return { detail, events: events.items }
  } catch (e) {
    if (isForbidden(e)) throw e
    for (const result of await Promise.allSettled(jobs)) if (result.status === 'rejected' && isForbidden(result.reason)) throw result.reason
    throw e
  }
}

export type CasePage = { items: CaseItem[]; page: number; size: number; total_count: number }
export const readCases = (query: string) => request<CasePage>('GET', `/cases?${query}`)

/** 접수한 답변의 상태. 기다리는 동안 로그인이 바뀌었으면 자료를 주지 않는다. */
export async function readReply(caseId: string, replyId: string): Promise<ReplyStatus> {
  const token = getToken()
  const status = await request<ReplyStatus>('GET', `${casePath(caseId)}/replies/${encodeURIComponent(replyId)}`)
  if (getToken() !== token) throw new ApiError(0, '로그인이 바뀌었습니다. 다시 확인해 주세요.')
  if (status.reply_id !== replyId) throw new ApiError(0, '답변 번호가 일치하지 않습니다.')
  return { reply_id: replyId, status: status.status, sent_at: status.sent_at }
}

/** 본문은 이 방문의 접수 결과에서만 이어 쓴다. 상세의 보낸 답변은 별도 카드로 다시 표시하지 않는다. */
export function restoreReplies(detail: CaseDetail, now: ReplyCardData[]): ReplyCardData[] {
  const sent = new Set(detail.replies.map((item) => item.reply_id))
  const cards = new Map<string, ReplyCardData>()
  for (const item of now) {
    if (item.case_id === detail.case_id && item.body !== undefined && !sent.has(item.reply_id)) cards.set(item.reply_id, item)
  }
  for (const { reply_id, status, sent_at } of detail.reply_statuses ?? []) {
    if (sent.has(reply_id) || (status !== 'QUEUED' && status !== 'FAILED')) continue
    const known = cards.get(reply_id)
    if (known?.status === 'SENT') continue
    cards.set(reply_id, { ...known, case_id: detail.case_id, reply_id, status, sent_at })
  }
  return [...cards.values()]
}

/** 접수한 답변을 더한다. 같은 키로 다시 보내면 최초 접수 결과(QUEUED)가 오므로, 이미 아는 답변의 상태는 덮지 않는다. */
export const addReply = (now: ReplyCardData[], made: Reply): ReplyCardData[] => (now.some((reply) => reply.reply_id === made.reply_id) ? now : [...now, made])

/** 조회한 상태를 그 답변에만 반영한다. */
export const updateReply = (now: ReplyCardData[], next: ReplyStatus): ReplyCardData[] =>
  now.map((reply) => (reply.reply_id === next.reply_id && reply.status !== 'SENT' ? { ...reply, ...next } : reply))

/** 문의 상세 화면의 상태. error가 있거나 data가 없으면 답변을 하나도 그리지 않는다. */
export type CaseScreen = { data?: LoadedCase; error?: string; loading: boolean; replies: ReplyCardData[] }

/** 조회가 끝난 상세 화면. 실패하면 이전 내용과 카드를 모두 지운다. */
export const nextLoaded = (now: CaseScreen, result: Result<LoadedCase | undefined>): CaseScreen =>
  ({ ...result, loading: false, replies: result.data ? restoreReplies(result.data.detail, now.replies) : [] })

/** 접수 결과를 상세 화면에 더한다. 이미 보낸 답변에 있으면 카드를 따로 만들지 않는다. */
export const acceptReply = (now: CaseScreen, made: Reply): CaseScreen =>
  now.data?.detail.replies.some((reply) => reply.reply_id === made.reply_id) ? now : { ...now, replies: addReply(now.replies, made) }

/** 이 상태를 그린 화면에 답변의 번호와 상태가 보이는지. 카드와 보낸 답변 중 어느 쪽이든 된다. */
export const isReplyShown = ({ data, error, replies }: CaseScreen, replyId: string): boolean =>
  !error && !!data && [...data.detail.replies, ...replies].some((reply) => reply.reply_id === replyId)

/** 서버가 저장하지 않았다고 분명히 답한 실패. */
const isRefused = (e: unknown) => e instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(e.status)

type CaseWriteMethod = 'POST' | 'PATCH'

async function patchLinks<T>(path: string, body: unknown, key: string): Promise<T> {
  const token = getToken()
  if (!token) throw new ApiError(401, '다시 로그인해 주세요.')
  let response: Response
  try {
    response = await fetch(`/api/v1/admin${path}`, {
      method: 'PATCH',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', 'Idempotency-Key': key },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(15_000),
    })
  } catch {
    throw new ApiError(0, '인터넷 연결을 확인하고 같은 내용으로 다시 시도해 주세요.')
  }
  const envelope = await response.json().catch(() => null)
  if (response.status === 401 && token === getToken()) window.dispatchEvent(new Event('moata-expired'))
  if (!response.ok || !envelope) throw new ApiError(response.status, envelope?.message ?? '잠시 후 다시 시도해 주세요.')
  return envelope.data
}

/**
 * 문의 쓰기를 한 번에 하나만 보낸다. 결과를 모르는 내용을 그대로 다시 보내면 같은 키를 써서 두 번 저장되지 않는다.
 * 본문은 결과를 모르는 동안만 기억한다. 한 번이라도 결과를 몰랐던 내용은 나중에 거절돼도 성공할 때까지 키를 지킨다.
 * 보내는 중에 또 부르면 보내지 않고 undefined를 준다. subscribe는 보내기 시작과 끝을 알린다.
 * wasDenied는 마지막 POST가 권한 거부(403)로 끝났는지 알려 준다. 끝을 알리기 전에 정해진다.
 * hasUnsettled는 send로 보내는 중이거나 결과를 모르는 요청이 남았는지 알려 준다.
 * sendWith는 밖에서 정한 키로 보내고, 끝을 알리기 전에 ended로 자료나 오류를 준다.
 */
export function createSender(newKey: () => string = () => crypto.randomUUID()) {
  const keys = new Map<string, string>()
  const listeners = new Set<() => void>()
  let busy = false
  let denied = false
  const setBusy = (next: boolean) => {
    busy = next
    listeners.forEach((listener) => listener())
  }
  async function sendRequest<T>(method: CaseWriteMethod, key: string, path: string, body: unknown, ended: (data: T | undefined, error?: unknown) => void): Promise<T> {
    denied = false
    setBusy(true)
    try {
      const data = await (method === 'PATCH' ? patchLinks<T>(path, body, key) : request<T>(method, path, body, key))
      ended(data)
      return data
    } catch (e) {
      denied = isForbidden(e)
      ended(undefined, e)
      throw e
    } finally {
      setBusy(false)
    }
  }
  return {
    isBusy: () => busy,
    wasDenied: () => denied,
    hasUnsettled: () => keys.size > 0,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    async send<T>(path: string, body: unknown, method: CaseWriteMethod = 'POST'): Promise<T | undefined> {
      if (busy) return undefined
      const content = `${method}\n${path}\n${JSON.stringify(body)}`
      const unsettled = keys.get(content)
      const key = unsettled ?? newKey()
      keys.set(content, key)
      return sendRequest<T>(method, key, path, body, (_, error) => {
        if (error === undefined || (!unsettled && isRefused(error))) keys.delete(content)
      })
    },
    async sendWith<T>(key: string, path: string, body: unknown, ended: (data: T | undefined, error?: unknown) => void): Promise<T | undefined> {
      return busy ? undefined : sendRequest<T>('POST', key, path, body, ended)
    },
  }
}
export type Sender = ReturnType<typeof createSender>

/** 재시도 키를 함께 쓸 수 있는 범위. 운영자·로그인·역할·권한 중 하나라도 바뀌면 달라진다. */
export const accessOf = ({ operator_id, expires_at, role, permissions }: Pick<Operator, 'operator_id' | 'expires_at' | 'role' | 'permissions'>) =>
  JSON.stringify([operator_id, expires_at, role, [...permissions].sort()])

const DROPPED = '로그인과 권한을 다시 확인하면서 이전 입력과 요청을 지웠습니다. 최신 내용에서 저장 여부를 먼저 확인하고, 필요하면 새로 입력해 주세요.'

const CHANGED = '로그인이 바뀌어 이전 화면을 닫았습니다. 다시 확인해 주세요.'
const SAVED = '이전 대리 접수가 저장된 것을 확인했습니다. 목록에서 찾아보고, 새 문의만 접수해 주세요.'
const REFUSED = '이전 대리 접수가 거절돼 저장되지 않았습니다. 필요하면 새로 접수해 주세요.'
const DIFFERENT = '결과를 모르는 이전 접수와 내용이 달라 보내지 않았습니다. 접수자, 접수자 ID, 분류, 중요도, 문의 내용을 그때와 똑같이 입력해 주세요.'
const UNPROVABLE = '이 브라우저에서는 중복 접수를 막을 수 없어 보내지 않았습니다.'
const UNSAVED = '중복 접수를 막을 기록을 이 탭에 저장하지 못해 보내지 않았습니다.'
const REPLY_UNPROVABLE = '이 브라우저에서는 중복 답변을 막을 수 없어 접수하지 않았습니다.'
const REPLY_UNSAVED = '중복 답변을 막을 기록을 이 탭에 저장하지 못해 접수하지 않았습니다.'
const REPLY_BROKEN = '이전 답변의 기록이 손상되거나 사라져, 중복을 막기 위해 접수하지 않았습니다. 처리 이력에 답변이 있는지 먼저 확인해 주세요.'
const REPLY_DIFFERENT = '결과를 모르는 이전 답변과 내용이 달라 접수하지 않았습니다. 이전 답변을 그때와 똑같이 입력해 결과를 먼저 확인해 주세요.'

const RECEIVE = '/cases' // 대리 접수 주소

/**
 * 결과를 모르는 대리 접수의 복구 기록. 운영자마다 하나씩 이 탭의 sessionStorage에만 둔다. 토큰, 본문, 결과는 넣지 않는다.
 * check는 운영자와 본문을 key로 섞은 비가역 검증값이다. retried면 같은 키를 두 번 이상 보냈으므로 처음 요청의 거절로 지우지 않는다.
 */
type Slot = { key: string; check: string; retried: boolean }

const slotName = (operatorId: string) => `moata-admin-receive:${operatorId}`
const endings = new Map<string, string>() // 이 페이지에서 결과를 확인한 키와 그 안내. 다른 문의 화면이 보낸 요청의 결과도 알 수 있다

/** 기록이 없으면 null, 읽지 못하거나 손상됐으면 undefined다. */
function readSlot(operatorId: string): Slot | null | undefined {
  try {
    const text = sessionStorage.getItem(slotName(operatorId))
    if (text === null) return null
    const { key, check, retried } = JSON.parse(text) as Slot
    const valid = typeof key === 'string' && key !== '' && /^[0-9a-f]{64}$/.test(check) && typeof retried === 'boolean'
    return valid ? { key, check, retried } : undefined
  } catch {
    return undefined
  }
}

/** 저장한 그대로 다시 읽힐 때만 true다. */
function writeText(name: string, text: string): boolean {
  try {
    sessionStorage.setItem(name, text)
    return sessionStorage.getItem(name) === text
  } catch {
    return false
  }
}

const writeSlot = (operatorId: string, slot: Slot) => writeText(slotName(operatorId), JSON.stringify(slot))

/** 지우지 못하면 기록이 남아 같은 내용만 원래 키로 다시 보내게 되므로 중복 저장되지 않는다. */
function eraseSlot(operatorId: string, key: string) {
  if (readSlot(operatorId)?.key !== key) return
  try {
    sessionStorage.removeItem(slotName(operatorId))
  } catch { /* 위 설명대로 남겨 둔다 */ }
}

/** 짧은 본문도 추측하기 어렵게 PBKDF2를 쓴다. 계산할 수 없는 브라우저면 undefined다. */
async function proofOf(key: string, operatorId: string, content: string): Promise<string | undefined> {
  try {
    const encoder = new TextEncoder()
    const source = await crypto.subtle.importKey('raw', encoder.encode(`${operatorId}\n${content}`), 'PBKDF2', false, ['deriveBits'])
    const bits = await crypto.subtle.deriveBits({ name: 'PBKDF2', hash: 'SHA-512', salt: encoder.encode(key), iterations: 210_000 }, source, 256)
    return [...new Uint8Array(bits)].map((byte) => byte.toString(16).padStart(2, '0')).join('')
  } catch {
    return undefined
  }
}

/**
 * 화면이 결과를 받지 못한 답변의 복구 기록. 대리 접수와 따로, 운영자·문의마다 하나만 이 탭의 sessionStorage에 둔다.
 * 본문마다 두면 결과를 모르는 답변을 고쳐 보낼 때 새 키가 생겨 둘 다 저장될 수 있다.
 * proof는 proofOf로 만든 비가역 값이라 본문을 남기지 않는다. 같은 본문을 다시 제출할 때만 이 키로 보낸다.
 */
type ReplySlot = { key: string; proof: string; retried: boolean }

const replySlotName = (operatorId: string, caseId: string) => `moata-admin-reply:${operatorId}:${caseId}`

/** 기록이 없으면 null, 읽지 못하거나 손상됐으면 undefined다. */
function readReplySlot(name: string): ReplySlot | null | undefined {
  try {
    const text = sessionStorage.getItem(name)
    if (text === null) return null
    const { key, proof, retried } = JSON.parse(text) as ReplySlot
    const valid = typeof key === 'string' && key !== '' && /^[0-9a-f]{64}$/.test(proof) && typeof retried === 'boolean'
    return valid ? { key, proof, retried } : undefined
  } catch {
    return undefined
  }
}

/** 지우지 못하면 기록이 남아 같은 답변만 원래 키로 다시 보내게 되므로 중복 저장되지 않는다. */
function eraseReplySlot(name: string, key: string) {
  if (readReplySlot(name)?.key !== key) return
  try {
    sessionStorage.removeItem(name)
  } catch { /* 위 설명대로 남겨 둔다 */ }
}

/** 확인한 로그인이 보내는 순간에도 그대로인지 비교하는 데만 쓴다. client.ts가 로그인을 저장하는 이름과 같아야 하고, 다르면 접수를 보내지 않는다. */
const currentToken = () => sessionStorage.getItem('moata-admin-token')

/** 대리 접수를 받는 방법. recover면 결과를 모르는 접수와 같은 내용만 원래 키로 보내고, blocked면 기록을 믿을 수 없어 보내지 않는다. */
export type Receive = 'ready' | 'recover' | 'blocked'

type Open = { operator: Operator; sender: Sender; notice?: string; receive: Receive; draining: boolean; round: number }

/**
 * place는 확인한 화면(목록은 '', 상세는 문의 ID)이다. checking이면 open이 있어도 보이거나 보내지 않는다.
 * draining이면 이 운영자가 버린 요청이 아직 진행 중이라 새로 보내지 못한다.
 * round가 바뀌면 이전 요청의 결과가 달라졌으므로, 화면은 입력을 비우고 그 뒤에 새로 조회한 내용만 써야 한다.
 */
export type GateState = { place: string | null; checking: boolean; error?: string; open?: Open }
type Held = { access: string; operatorId: string; sender: Sender; token: string | null }
type Passed = { operator: Operator; access: string; token: string | null; turn: number; proof?: string }

/**
 * 문의 화면에 들어올 때와 POST 직전마다 서버에서 지금 로그인과 권한을 확인한다.
 * 역할이 바뀌어도 문의 권한이 그대로면 403이 오지 않으므로, 거절을 기다리지 않고 먼저 묻는다.
 * 확인한 결과가 전과 같을 때만 sender와 키를 이어 쓴다. 바뀌었거나 확인하지 못하면 버리고, 보내려던 내용도 보내지 않는다.
 * 버린 요청은 자동으로 다시 보내지 않는다. 같은 운영자가 다시 들어오면 notice로 저장 여부부터 확인하게 한다.
 * 대리 접수는 브라우저가 기다리기를 그만둔 뒤에도 서버에 저장될 수 있고, 목록만 봐서는 그 요청인지 알 수 없다.
 * 그래서 보내기 직전에 남긴 기록(Slot)으로, 보낸 화면이 성공을 받거나 처음 요청의 거절이 확인될 때까지 같은 운영자가 같은 내용을 직접 다시 입력한 경우만 원래 키로 보낸다.
 * 버린 요청이 아직 진행 중이면 끝날 때까지 그 운영자의 새 요청을 막고, 늦은 자료와 오류는 전하지 않는다.
 * 문의 조회는 look으로 한다. 조회가 403이면 화면과 키를 버리고, 운영자가 다시 들어올 때까지 스스로 확인하거나 조회하지 않는다.
 * 대리 접수가 아닌 요청의 키와 본문을 기억하므로 문의 화면마다 하나씩 만들고 화면과 함께 버린다.
 */
export function createGate(newKey: () => string = () => crypto.randomUUID()) {
  const listeners = new Set<() => void>()
  let state: GateState = { place: null, checking: false }
  let turn = 0
  let visit = 0 // 화면에 들어오거나 떠난 횟수
  let held: Held | null = null
  let dropped: string | null = null // 보내지 못했거나 결과를 모르는 채 버린 요청의 운영자
  const leftovers = new Set<Held>() // 버렸지만 요청이 아직 진행 중인 접근
  const seen = new Map<string, string>() // 운영자마다 이 화면이 아는 복구 기록의 키
  const unsettledReplies = new Map<string, string>() // 답변 기록 이름마다 이 화면이 보냈지만 결과를 모르는 키
  let round = 0

  const set = (next: GateState) => {
    state = next
    listeners.forEach((listener) => listener())
  }
  const discard = () => {
    if (held?.sender.hasUnsettled()) dropped = held.operatorId
    if (held?.sender.isBusy()) leftovers.add(held)
    held = null
  }
  /** 접근을 버린다. 열린 화면이 있으면 보내기 전 확인까지 취소하고 닫는다. */
  const close = (error: string) => {
    discard()
    if (!state.open) return
    turn += 1
    set({ place: state.place, checking: false, error })
  }
  const isDraining = (operatorId: string) => [...leftovers].some((left) => left.operatorId === operatorId)

  /** 대리 접수를 받을 방법을 정한다. 알던 기록이 결과 없이 사라졌으면 새 키를 만들지 않도록 막는다. ending은 한 번만 준다. */
  function receivable({ operator_id: me, permissions }: Operator): { receive: Receive; ending?: string } {
    const slot = readSlot(me)
    const known = seen.get(me)
    const ending = slot === null && known !== undefined ? endings.get(known) : undefined
    const receive = slot ? 'recover' : slot === null && (known === undefined || ending) ? 'ready' : 'blocked'
    // 문의를 볼 수 없는 동안은 안내도 보이지 않으므로 권한을 되찾을 때까지 남긴다
    if (permissions.includes('CASE_READ')) {
      if (slot) seen.set(me, slot.key)
      else if (receive === 'ready') seen.delete(me)
    }
    return { receive, ending }
  }

  /** 요청이 끝난 뒤 같은 운영자의 열린 화면을 맞춘다. 다른 운영자의 화면은 건드리지 않는다. */
  function renew(operatorId: string, abandoned: boolean) {
    const { open } = state
    if (!open || open.operator.operator_id !== operatorId) return
    const { receive, ending } = receivable(open.operator)
    if (abandoned || ending) round += 1
    set({ ...state, open: { ...open, receive, notice: ending ?? open.notice, draining: isDraining(operatorId), round } })
  }

  /** 보낸 화면이 결과를 받을 수 있는지 알려 준다. from을 주면 접근이 그대로여도 그때의 화면을 떠났으면 받을 수 없다. */
  const canGet = (mine: Held, from = visit) => held === mine && visit === from

  /** 보낸 결과를 전한다. 받을 수 없으면 자료도 오류도 전하지 않고 화면만 맞춘다. from을 주면 접근을 버리지 않았어도 화면을 맞춘다. */
  async function settle<T>(mine: Held, sending: Promise<T | undefined>, from?: number): Promise<T | undefined> {
    try {
      const data = await sending
      return canGet(mine, from) ? data : undefined
    } catch (e) {
      if (canGet(mine, from)) throw e
      return undefined
    } finally {
      leftovers.delete(mine)
      if (from !== undefined || held !== mine) renew(mine.operatorId, held !== mine)
    }
  }

  /** 마지막으로 시작한 확인만 결과를 준다. 그사이 화면을 옮겼거나 확인에 실패하면 undefined다. ready를 주면 그것부터 기다린다. */
  async function check(place: string, open?: Open, ready?: Promise<string | undefined>): Promise<Passed | undefined> {
    const mine = ++turn
    set({ place, checking: true, open })
    try {
      const proof = ready && (await ready)
      if (mine !== turn) return undefined
      const token = currentToken()
      const operator = await request<Operator>('GET', '/auth/me')
      const access = accessOf(operator)
      if (currentToken() !== token) throw new ApiError(0, CHANGED)
      return mine === turn ? { operator, access, token, turn: mine, proof } : undefined
    } catch (e) {
      if (mine === turn) {
        discard()
        set({ place, checking: false, error: messageOf(e) })
      }
      return undefined
    }
  }

  function admit(place: string, { operator, access, token }: Passed) {
    const me = operator.operator_id
    const same = held?.access === access && held.token === token ? held : null
    if (!same) discard()
    const now = same ?? { access, operatorId: me, sender: createSender(newKey), token }
    held = now
    const { receive, ending } = receivable(operator)
    if (ending) round += 1
    const notice = [ending, dropped === me && DROPPED].filter(Boolean).join(' ') || undefined
    // 문의를 볼 수 없는 동안은 안내도 보이지 않으므로, 권한을 되찾아 볼 때까지 남긴다
    if (operator.permissions.includes('CASE_READ')) dropped = null
    set({ place, checking: false, open: { operator, sender: now.sender, notice, receive, draining: isDraining(me), round } })
  }

  /**
   * 대리 접수를 확인한 뒤 한 번 보낸다. 결과를 모르는 접수가 있으면 내용이 같을 때만 원래 키로 보낸다.
   * 화면이 알던 기록이 그사이 바뀌었으면 보내지 않고 새 상태만 보인다.
   * 저장된 결과는 accept로 화면에 바로 넘기고, 화면이 받았다고(true) 답할 때만 기록을 지운다.
   */
  async function receive<T>(place: string, open: Open, body: unknown, accept?: (data: T) => boolean): Promise<T | undefined> {
    const { operator_id: me, permissions } = open.operator
    if (open.receive === 'blocked' || !permissions.includes('CASE_READ') || !permissions.includes('CASE_WRITE')) return undefined
    const known = seen.get(me) ?? null
    const key = known ?? newKey()
    if (!known) dropped = me
    const passed = await check(place, open, proofOf(key, me, JSON.stringify(body)))

    // 여기부터 보낼 때까지는 기다리지 않는다. 확인한 로그인과 기록이 그대로일 때만 보낸다
    if (!passed || passed.turn !== turn) return undefined
    const { token, proof } = passed
    if (!token || currentToken() !== token) {
      close(CHANGED)
      return undefined
    }
    const mine = held
    if (!mine || mine.access !== passed.access) {
      admit(place, passed)
      return undefined
    }
    dropped = null
    const slot = readSlot(me)
    if ((slot ? slot.key : slot) !== known) {
      admit(place, passed)
      return undefined
    }
    const refuse = (message: string) => {
      admit(place, passed)
      return new ApiError(0, message)
    }
    if (!proof) throw refuse(UNPROVABLE)
    if (slot && slot.check !== proof) throw refuse(DIFFERENT)
    if (!writeSlot(me, { key, check: proof, retried: slot !== null })) {
      if (!slot) eraseSlot(me, key)
      throw refuse(UNSAVED)
    }

    const from = visit
    const sending = mine.sender.sendWith<T>(key, RECEIVE, body, (data, error) => {
      if (held === mine && currentToken() !== token) close(CHANGED)
      // 다시 보낸 적이 없는 첫 요청의 거절만 저장되지 않았다는 증거다
      const refused = !slot && isRefused(error) && readSlot(me)?.retried === false
      // 성공은 보낸 화면이 받을 때만 기록을 지운다. 못 받으면 남겨, 나중에 열린 화면도 새 키로 또 저장하지 않게 한다
      // 넘기기와 지우기 사이에는 기다리지 않는다. 기다리면 그사이 온 조회 403이 화면을 닫아 결과와 기록이 모두 사라진다
      const here = canGet(mine, from)
      const received = here && !!data && accept?.(data) === true
      if (!received && !refused) return
      endings.set(key, data ? SAVED : REFUSED)
      eraseSlot(me, key)
      if (here) seen.delete(me) // 보낸 화면이 결과를 직접 받으므로 따로 알리지 않는다
    })
    admit(place, passed)
    return settle(mine, sending, from)
  }

  return {
    read: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    async enter(place: string): Promise<void> {
      visit += 1
      const passed = await check(place)
      if (passed) admit(place, passed)
    },
    /** 화면을 떠난다. 진행 중인 확인은 버린다. 로그인이 남아 있으면 키는 지켰다가 다음 확인에서 비교한다. */
    leave() {
      visit += 1
      turn += 1
      if (!hasToken()) discard()
      set({ place: null, checking: false })
    },
    /**
     * 문의를 조회한다. 목록 403은 같은 접근 전체를 닫는다. 상세와 답변은 같은 방문·문의·로그인에서만 응답을 받는다.
     * 이미 버린 접근의 늦은 응답은 자료도 오류도 전하지 않고 undefined를 준다. 새 화면에는 영향이 없다.
     */
    async look<T>(job: () => Promise<T>, caseId?: string): Promise<T | undefined> {
      const mine = held
      if (!mine) return undefined
      const from = visit
      const current = () => {
        if (held !== mine) return false
        if (caseId === undefined) return true
        if (from !== visit || state.place !== caseId || !state.open?.operator.permissions.includes('CASE_READ')) return false
        if (mine.token && currentToken() === mine.token) return true
        close(CHANGED)
        return false
      }
      if (!current()) return undefined
      try {
        const data = await job()
        return current() ? data : undefined
      } catch (e) {
        if (!current()) return undefined
        if (!isForbidden(e)) throw e
        close(messageOf(e)) // 화면이 닫혀 있으면 진행 중인 확인이 새 키로 연다
        return undefined
      }
    },
    /**
     * 확인한 뒤 한 번 보낸다. 보내지 않았으면 undefined를 주고, 대리 접수를 보내지 않은 까닭을 입력에서 고쳐야 하면 오류를 던진다.
     * accept는 대리 접수에만 쓴다. 결과를 화면에 보인 뒤 true를 줘야 하고, 주지 않으면 결과를 모르는 접수로 남는다.
     */
    async write<T>(path: string, body: unknown, accept?: (data: T) => boolean, method: CaseWriteMethod = 'POST'): Promise<T | undefined> {
      const { place, checking, open } = state
      if (place === null || !open || checking || open.draining || open.sender.isBusy()) return undefined
      if (path === RECEIVE) return receive<T>(place, open, body, accept)
      const from = visit
      dropped = open.operator.operator_id
      const passed = await check(place, open)
      if (!passed) return undefined
      if (method === 'PATCH' && (from !== visit || passed.turn !== turn)) return undefined
      const mine = held
      if (!mine || mine.access !== passed.access) {
        admit(place, passed)
        return undefined
      }
      if (method === 'PATCH' && (!passed.token || currentToken() !== passed.token)) {
        close(CHANGED)
        return undefined
      }
      dropped = null
      const sending = open.sender.send<T>(path, body, method) // 화면을 다시 열기 전에 보내는 중으로 바꾼다
      admit(place, passed)
      if (method === 'POST') return settle(mine, sending)
      return settle(mine, sending.finally(() => {
        if (held === mine && currentToken() !== passed.token) close(CHANGED)
      }), from)
    },
    /**
     * 열려 있는 문의에 답변을 한 번 접수한다. 화면 방문과 로그인이 확인 전과 같을 때만 보내고, 보내지 않았으면 undefined를 준다.
     * 결과를 모르는 답변이 있으면 본문이 같을 때만 원래 키로 보내고, 다르거나 기록을 믿을 수 없으면 보내지 않고 오류를 던진다.
     * 결과는 accept로 화면에 바로 넘긴다. 화면이 받았다고(true) 답하거나 처음 요청이 거절됐을 때만 복구 기록을 지운다.
     */
    async reply(caseId: string, body: string, accept: (reply: Reply) => boolean): Promise<Reply | undefined> {
      const { place, checking, open } = state
      if (place !== caseId || !open || checking || open.draining || open.sender.isBusy()) return undefined
      const { operator_id: me, permissions } = open.operator
      if (!permissions.includes('CASE_READ') || !permissions.includes('CASE_WRITE')) return undefined
      const from = visit
      const path = `${casePath(caseId)}/replies`
      dropped = me
      const passed = await check(place, open, proofOf(path, me, body))

      // 여기부터 보낼 때까지는 기다리지 않는다
      if (!passed || from !== visit || passed.turn !== turn) return undefined
      const { token, proof } = passed
      if (!token || currentToken() !== token || held?.token !== token) {
        close(CHANGED)
        return undefined
      }
      const mine = held
      if (!mine || mine.access !== passed.access) {
        admit(place, passed)
        return undefined
      }
      dropped = null
      const refuse = (message: string) => {
        admit(place, passed)
        return new ApiError(0, message)
      }
      if (!proof) throw refuse(REPLY_UNPROVABLE)
      const name = replySlotName(me, caseId)
      const slot = readReplySlot(name)
      const known = unsettledReplies.get(name)
      // 결과를 모르는데 기록이 사라지거나 바뀌었으면 새 키를 만들지 않는다
      if (slot === undefined || (known !== undefined && slot?.key !== known)) throw refuse(REPLY_BROKEN)
      if (slot && slot.proof !== proof) throw refuse(REPLY_DIFFERENT)
      const key = slot?.key ?? newKey()
      if (!writeText(name, JSON.stringify({ key, proof, retried: slot !== null } satisfies ReplySlot))) {
        if (!slot) eraseReplySlot(name, key)
        throw refuse(REPLY_UNSAVED)
      }
      unsettledReplies.set(name, key)

      const sending = mine.sender.sendWith<Reply>(key, path, { body }, (data, error) => {
        if (held === mine && currentToken() !== token) close(CHANGED)
        // 다시 보낸 적이 없는 첫 요청의 거절만 저장되지 않았다는 증거다
        const refused = !slot && isRefused(error) && readReplySlot(name)?.retried === false
        if (data && (data.case_id !== caseId || !data.reply_id)) throw new ApiError(0, '답변 접수 결과를 확인할 수 없습니다.')
        const received = canGet(mine, from) && !!data && accept(data) === true
        if (!received && !refused) return
        unsettledReplies.delete(name)
        eraseReplySlot(name, key)
      })
      admit(place, passed)
      return settle(mine, sending, from)
    },
  }
}
export type Gate = ReturnType<typeof createGate>

/** 목록을 다시 조회한다. query가 null이면 지금 적용된 조건을 그대로 쓴다. */
export const nextSearch = (now: { query: string; turn: number }, query: string | null) => ({ query: query ?? now.query, turn: now.turn + 1 })

/** 상세를 다시 조회하는 동안의 화면. 권한이 거부됐다면 다시 확인될 때까지 이전 내용을 지운다. */
export const nextLoading = <T>(now: { data?: T }, denied: boolean): { data?: T; loading: boolean } => ({ data: denied ? undefined : now.data, loading: true })

/** 마지막으로 시작한 조회의 결과만 전한다. 화면을 떠나면 cancel로 늦은 응답을 버린다. */
export function createLatest() {
  let turn = 0
  return {
    async run<T>(job: () => Promise<T>, done: (result: Result<T>) => void): Promise<void> {
      const mine = ++turn
      const result: Result<T> = await job().then((data) => ({ data }), (e) => ({ error: messageOf(e) }))
      if (mine === turn) done(result)
    },
    cancel() {
      turn += 1
    },
  }
}

/** 화면에 보일 작업. 인수는 담당자가 처리할 수 없을 때만 되는데, 그 판단은 서버가 한다. */
export function actionsFor(item: Pick<CaseItem, 'status' | 'assignee_id'>, operator: { operator_id: string; permissions: string[] }) {
  const can = operator.permissions.includes('CASE_WRITE')
  const mine = item.assignee_id === operator.operator_id
  const working = can && item.status === 'IN_PROGRESS'
  return {
    assign: can && item.status !== 'RESOLVED' && item.assignee_id === null,
    transfer: working && mine,
    takeOver: working && item.assignee_id !== null && !mine,
    note: working && mine,
    resolve: working && mine,
    reopen: can && item.status === 'RESOLVED' && mine,
    reply: can && mine, // 완료한 문의에도 답변할 수 있다
  }
}
