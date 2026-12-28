import { ApiError, request, type Operator } from './client.ts'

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

export async function readCase(id: string): Promise<LoadedCase> {
  const [detail, events] = await Promise.all([
    request<CaseDetail>('GET', casePath(id)),
    request<{ items: CaseEvent[] }>('GET', `${casePath(id)}/events`),
  ])
  return { detail, events: events.items }
}

/** 서버가 저장하지 않았다고 분명히 답한 실패. */
const isRefused = (e: unknown) => e instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(e.status)

/**
 * POST를 한 번에 하나만 보낸다. 결과를 모르는 내용을 그대로 다시 보내면 같은 키를 써서 두 번 저장되지 않는다.
 * 본문은 결과를 모르는 동안만 기억한다. 한 번이라도 결과를 몰랐던 내용은 나중에 거절돼도 성공할 때까지 키를 지킨다.
 * 보내는 중에 또 부르면 보내지 않고 undefined를 준다. subscribe는 보내기 시작과 끝을 알린다.
 * wasDenied는 마지막 POST가 권한 거부(403)로 끝났는지 알려 준다. 끝을 알리기 전에 정해진다.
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

/** 재시도 키를 함께 쓸 수 있는 범위. 운영자·로그인·권한 중 하나라도 바뀌면 달라진다. */
export const accessOf = ({ operator_id, expires_at, permissions }: Pick<Operator, 'operator_id' | 'expires_at' | 'permissions'>) =>
  JSON.stringify([operator_id, expires_at, [...permissions].sort()])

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
