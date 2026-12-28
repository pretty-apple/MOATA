import { ApiError, hasToken, request, type Operator } from './client.ts'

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
  resolution: { evidence: string; result: string; resolved_at: string } | null
}
export type CaseEvent = { entry_id: string; type: string; operator_id: string; note: string | null; previous_entry_id: string | null; occurred_at: string }
export type LoadedCase = { detail: CaseDetail; events: CaseEvent[] }
export type Result<T> = { data: T; error?: undefined } | { data?: undefined; error: string }

export const casePath = (id: string) => `/cases/${encodeURIComponent(id)}`
export const messageOf = (e: unknown) => (e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')

/** 다른 사람이 먼저 바꿨거나 담당이 옮겨 간 실패. 화면이 낡았으므로 다시 불러온다. */
export const isStale = (e: unknown) => e instanceof ApiError && [403, 404, 409].includes(e.status)

const isForbidden = (e: unknown) => e instanceof ApiError && e.status === 403

/** 상세와 이력을 함께 읽는다. 다른 실패가 먼저 와도 둘 중 하나가 권한 거부(403)면 그것을 알린다. */
export async function readCase(id: string): Promise<LoadedCase> {
  const jobs = [
    request<CaseDetail>('GET', casePath(id)),
    request<{ items: CaseEvent[] }>('GET', `${casePath(id)}/events`),
  ] as const
  try {
    const [detail, events] = await Promise.all(jobs)
    return { detail, events: events.items }
  } catch (e) {
    if (isForbidden(e)) throw e
    for (const result of await Promise.allSettled(jobs)) if (result.status === 'rejected' && isForbidden(result.reason)) throw result.reason
    throw e
  }
}

export type CasePage = { items: CaseItem[]; page: number; size: number; total_count: number }
export const readCases = (query: string) => request<CasePage>('GET', `/cases?${query}`)

/** 서버가 저장하지 않았다고 분명히 답한 실패. */
const isRefused = (e: unknown) => e instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(e.status)

/**
 * POST를 한 번에 하나만 보낸다. 결과를 모르는 내용을 그대로 다시 보내면 같은 키를 써서 두 번 저장되지 않는다.
 * 본문은 결과를 모르는 동안만 기억한다. 한 번이라도 결과를 몰랐던 내용은 나중에 거절돼도 성공할 때까지 키를 지킨다.
 * 보내는 중에 또 부르면 보내지 않고 undefined를 준다. subscribe는 보내기 시작과 끝을 알린다.
 * wasDenied는 마지막 POST가 권한 거부(403)로 끝났는지 알려 준다. 끝을 알리기 전에 정해진다.
 * hasUnsettled는 보내는 중이거나 결과를 모르는 요청이 남았는지 알려 준다. path를 주면 그 주소만 본다.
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
  return {
    isBusy: () => busy,
    wasDenied: () => denied,
    hasUnsettled: (path?: string) => [...keys.keys()].some((content) => path === undefined || content.startsWith(`${path}\n`)),
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    async send<T>(path: string, body: unknown): Promise<T | undefined> {
      if (busy) return undefined
      const content = `${path}\n${JSON.stringify(body)}`
      const unsettled = keys.get(content)
      const key = unsettled ?? newKey()
      keys.set(content, key)
      denied = false
      setBusy(true)
      try {
        const data = await request<T>('POST', path, body, key)
        keys.delete(content)
        return data
      } catch (e) {
        denied = e instanceof ApiError && e.status === 403
        if (!unsettled && isRefused(e)) keys.delete(content)
        throw e
      } finally {
        setBusy(false)
      }
    },
  }
}
export type Sender = ReturnType<typeof createSender>

/** 재시도 키를 함께 쓸 수 있는 범위. 운영자·로그인·역할·권한 중 하나라도 바뀌면 달라진다. */
export const accessOf = ({ operator_id, expires_at, role, permissions }: Pick<Operator, 'operator_id' | 'expires_at' | 'role' | 'permissions'>) =>
  JSON.stringify([operator_id, expires_at, role, [...permissions].sort()])

const DROPPED = '로그인과 권한을 다시 확인하면서 이전 입력과 요청을 지웠습니다. 최신 내용에서 저장 여부를 먼저 확인하고, 필요하면 새로 입력해 주세요.'

const RECEIVE = '/cases' // 대리 접수 주소

/**
 * place는 확인한 화면(목록은 '', 상세는 문의 ID)이다. checking이면 open이 있어도 보이거나 보내지 않는다.
 * mustCheck면 버린 대리 접수가 저장됐는지 목록에서 확인할 때까지 새로 접수하지 못한다.
 * draining이면 버린 요청이 아직 진행 중이라 새로 보내거나 확인하지 못한다. 끝나면 round가 바뀌고, 화면은 그 뒤에 새로 조회한 내용만 써야 한다.
 */
export type GateState = {
  place: string | null; checking: boolean; error?: string
  open?: { operator: Operator; sender: Sender; notice?: string; mustCheck: boolean; draining: boolean; round: number }
}
type Held = { access: string; operatorId: string; sender: Sender }

/**
 * 문의 화면에 들어올 때와 POST 직전마다 서버에서 지금 로그인과 권한을 확인한다.
 * 역할이 바뀌어도 문의 권한이 그대로면 403이 오지 않으므로, 거절을 기다리지 않고 먼저 묻는다.
 * 확인한 결과가 전과 같을 때만 sender와 키를 이어 쓴다. 바뀌었거나 확인하지 못하면 버리고, 보내려던 내용도 보내지 않는다.
 * 버린 요청은 자동으로 다시 보내지 않는다. 같은 운영자가 다시 들어오면 notice로 저장 여부부터 확인하게 한다.
 * 상세는 새로 조회해야 작업이 보이지만 대리 접수는 목록 없이도 쓸 수 있으므로, 목록에서 confirm할 때까지 막는다.
 * 버린 요청이 아직 진행 중이면 조회에 안 보여도 나중에 저장될 수 있다. 진행 중이라는 사실만 남겨 끝날 때까지 막고, 늦은 결과는 전하지 않는다.
 * 문의 조회는 look으로 한다. 조회가 403이면 화면과 키를 버리고, 운영자가 다시 들어올 때까지 스스로 확인하거나 조회하지 않는다.
 * 키와 본문을 기억하므로 문의 화면마다 하나씩 만들고 화면과 함께 버린다.
 */
export function createGate(newKey?: () => string) {
  const listeners = new Set<() => void>()
  let state: GateState = { place: null, checking: false }
  let turn = 0
  let held: Held | null = null
  let dropped: string | null = null // 보내지 못했거나 결과를 모르는 채 버린 요청의 운영자
  let unchecked: string | null = null // 그중 대리 접수를 버리고 아직 목록에서 확인하지 않은 운영자
  let draining = false // 버린 요청이 아직 진행 중인지. 그동안 새로 보내지 않으므로 많아야 하나다
  let round = 0 // 버린 요청이 끝난 횟수

  const set = (next: GateState) => {
    state = next
    listeners.forEach((listener) => listener())
  }
  const discard = () => {
    if (held?.sender.hasUnsettled()) dropped = held.operatorId
    if (held?.sender.hasUnsettled(RECEIVE)) unchecked = held.operatorId
    if (held?.sender.isBusy()) draining = true
    held = null
  }

  /** 보낸 결과를 전한다. 그사이 접근을 버렸다면 자료도 오류도 전하지 않고 끝났다는 것만 알린다. */
  async function settle<T>(mine: Held | null, sending: Promise<T | undefined>): Promise<T | undefined> {
    try {
      const data = await sending
      return held === mine ? data : undefined
    } catch (e) {
      if (held === mine) throw e
      return undefined
    } finally {
      if (held !== mine) {
        draining = false
        round += 1
        if (state.open) set({ ...state, open: { ...state.open, draining, round } })
      }
    }
  }

  /** 마지막으로 시작한 확인만 결과를 준다. 그사이 화면을 옮겼거나 확인에 실패하면 undefined다. */
  async function check(place: string, open?: GateState['open']) {
    const mine = ++turn
    set({ place, checking: true, open })
    try {
      const operator = await request<Operator>('GET', '/auth/me')
      const access = accessOf(operator)
      return mine === turn ? { operator, access } : undefined
    } catch (e) {
      if (mine === turn) {
        discard()
        set({ place, checking: false, error: messageOf(e) })
      }
      return undefined
    }
  }

  function admit(place: string, { operator, access }: { operator: Operator; access: string }) {
    const same = held?.access === access ? held : null
    if (!same) discard()
    const now = same ?? { access, operatorId: operator.operator_id, sender: createSender(newKey) }
    held = now
    const mustCheck = place === '' && unchecked === operator.operator_id
    const notice = mustCheck || dropped === operator.operator_id ? DROPPED : undefined
    // 문의를 볼 수 없는 동안은 안내도 보이지 않으므로, 권한을 되찾아 볼 때까지 남긴다
    if (operator.permissions.includes('CASE_READ')) dropped = null
    set({ place, checking: false, open: { operator, sender: now.sender, notice, mustCheck, draining, round } })
  }

  return {
    read: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    async enter(place: string): Promise<void> {
      const passed = await check(place)
      if (passed) admit(place, passed)
    },
    /** 화면을 떠난다. 진행 중인 확인은 버린다. 로그인이 남아 있으면 키는 지켰다가 다음 확인에서 비교한다. */
    leave() {
      turn += 1
      if (!hasToken()) discard()
      set({ place: null, checking: false })
    },
    /**
     * 문의를 조회한다. 403이면 이 조회를 시작한 접근을 버린다. 조건을 바꾸거나 화면을 옮긴 뒤에 온 403도 같은 접근이면 버린다.
     * 이미 버린 접근의 늦은 응답은 자료도 오류도 전하지 않고 undefined를 준다. 새 화면에는 영향이 없다.
     */
    async look<T>(job: () => Promise<T>): Promise<T | undefined> {
      const mine = held
      if (!mine) return undefined
      try {
        const data = await job()
        return held === mine ? data : undefined
      } catch (e) {
        if (held !== mine) return undefined
        if (!isForbidden(e)) throw e
        discard()
        // 화면이 닫혀 있으면 진행 중인 확인이 새 키로 연다. 열려 있으면 보내기 전 확인까지 취소하고 닫는다
        if (state.open) {
          turn += 1
          set({ place: state.place, checking: false, error: messageOf(e) })
        }
        return undefined
      }
    },
    /** 운영자가 조회된 목록에서 저장 여부를 확인했다. 이제 새로 접수할 수 있다. 버린 요청이 끝나기 전에는 확인으로 치지 않는다. */
    confirm() {
      const { checking, open } = state
      if (checking || !open?.mustCheck || open.draining) return
      unchecked = null
      set({ ...state, open: { ...open, notice: undefined, mustCheck: false } })
    },
    /** 확인한 뒤 한 번 보낸다. 보내지 않았으면 undefined를 준다. */
    async write<T>(path: string, body: unknown): Promise<T | undefined> {
      const { place, checking, open } = state
      if (place === null || !open || checking || open.mustCheck || open.draining || open.sender.isBusy()) return undefined
      dropped = open.operator.operator_id
      if (path === RECEIVE) unchecked = open.operator.operator_id
      const passed = await check(place, open)
      if (!passed) return undefined
      if (held?.access !== passed.access) {
        admit(place, passed)
        return undefined
      }
      dropped = null
      if (path === RECEIVE) unchecked = null
      const mine = held
      const sending = open.sender.send<T>(path, body) // 화면을 다시 열기 전에 보내는 중으로 바꾼다
      admit(place, passed)
      return settle(mine, sending)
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
  }
}
