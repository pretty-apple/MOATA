import { messageOf } from './cases.ts'
import { ApiError, getToken, request, type Operator } from './client.ts'

export type LostItem = {
  item_id: string; case_id: string; case_no: string; kind: 'LOST' | 'FOUND'; trip_id: string | null; item_name: string; features: string | null
  location: string | null; occurred_at: string | null; status: 'UNMATCHED' | 'MATCHED' | 'HANDED_OVER'; pair_id: string | null
}
export type Selection = { LOST?: string; FOUND?: string }
export type Sent = { kind: 'done' | 'unknown' | 'gone' } | { kind: 'refused'; status: number; message: string } | { kind: 'blocked'; message: string }
export type Notice = { tone: 'ok' | 'warn' | 'error'; text: string; again?: 'link' | 'read' }
type Page<T> = { items: T[]; total_count: number }
export type Link = { lost_case_id: string; found_case_id: string; reason: string }

const SIZE = 100

export async function findTripId(text: string): Promise<string | null> {
  const number = /^t-?0*(\d+)$/i.exec(text.trim())?.[1]
  if (!number) return text.trim()
  const tripNo = `T-${number.padStart(4, '0')}`
  const { items } = await request<Page<{ trip_id: string; trip_no: string }>>('GET', `/trips?keyword=${tripNo}&size=${SIZE}`)
  return items.find((trip) => trip.trip_no === tripNo)?.trip_id ?? null
}

export async function readTripItems(tripId: string): Promise<LostItem[]> {
  const found = new Map<string, LostItem>()
  for (let page = 1, last = 1; page <= last; page += 1) {
    const { items, total_count } = await request<Page<LostItem>>('GET', `/lost-items?trip_id=${encodeURIComponent(tripId)}&size=${SIZE}&page=${page}`)
    for (const item of items) found.set(item.item_id, item)
    last = Math.ceil(total_count / SIZE)
  }
  return [...found.values()]
}

export const isPaired = (item: LostItem) => item.status !== 'UNMATCHED' || item.pair_id !== null

export const partnerOf = (items: LostItem[], item: LostItem) =>
  items.find((other) => item.pair_id !== null && other.pair_id === item.pair_id && other.kind !== item.kind && other.status === item.status) ?? null

export function selectionOf(items: LostItem[], item: LostItem, now: Selection): Selection {
  const other = item.kind === 'LOST' ? 'FOUND' : 'LOST'
  const mine = { [item.kind]: item.item_id }
  if (isPaired(item)) {
    const partner = partnerOf(items, item)
    return partner ? { ...mine, [other]: partner.item_id } : mine
  }
  const kept = items.find((one) => one.item_id === now[other])
  return kept && !isPaired(kept) ? { ...mine, [other]: kept.item_id } : mine
}

export function actionsFor(lost: LostItem | undefined, found: LostItem | undefined, operator: Pick<Operator, 'permissions'>) {
  const can = !!lost && !!found && operator.permissions.includes('CASE_WRITE')
  return {
    link: can && !isPaired(lost) && !isPaired(found) && lost.trip_id !== null && lost.trip_id === found.trip_id,
    end: can && lost.status === 'MATCHED' && partnerOf([found], lost) !== null,
  }
}

export function createLinkKeys(newKey: () => string = () => crypto.randomUUID()) {
  const sent = new Map<string, { body: Link; key: string; retried: boolean }>()
  const contentOf = (operatorId: string, body: Link) => JSON.stringify([operatorId, body.lost_case_id, body.found_case_id, body.reason])
  return {
    keyFor(operatorId: string, body: Link) {
      const content = contentOf(operatorId, body)
      const before = sent.get(content)
      const key = before?.key ?? newKey()
      sent.set(content, { body, key, retried: !!before })
      return key
    },
    ended(operatorId: string, body: Link, kind: Sent['kind']) {
      const content = contentOf(operatorId, body)
      if (kind === 'done' || (kind === 'refused' && !sent.get(content)?.retried)) sent.delete(content)
    },
    observe(items: LostItem[]) {
      for (const [content, { body }] of sent) {
        const lost = items.find((item) => item.case_id === body.lost_case_id)
        if (lost && partnerOf(items, lost)?.case_id === body.found_case_id) sent.delete(content)
      }
    },
  }
}

export function outcomeOf(pairId: string, itemIds: [string, string], items: LostItem[] | undefined) {
  const both = itemIds.map((id) => items?.find((item) => item.item_id === id))
  if (both.some((item) => !item)) return 'UNKNOWN'
  if (both.every((item) => item!.pair_id !== pairId)) return 'UNLINKED'
  const [status, other] = both.map((item) => (item!.pair_id === pairId ? item!.status : null))
  return status === other && (status === 'MATCHED' || status === 'HANDED_OVER') ? status : 'UNKNOWN'
}

const OUTCOMES: Record<ReturnType<typeof outcomeOf>, Notice> = {
  HANDED_OVER: { tone: 'warn', text: '인계 완료된 상태입니다.' },
  UNLINKED: { tone: 'warn', text: '이전 연결은 해제된 상태입니다.' },
  MATCHED: { tone: 'warn', text: '아직 연결된 상태입니다. 요청이 늦게 처리될 수 있으니 다시 확인해 주세요.', again: 'read' },
  UNKNOWN: { tone: 'error', text: '처리 결과를 확인하지 못했습니다.', again: 'read' },
}

export function endNotice(action: 'unlink' | 'handover', sent: Sent, pairId: string, itemIds: [string, string], items: LostItem[] | undefined): Notice {
  if ('message' in sent) return { tone: 'error', text: sent.message }
  if (sent.kind === 'done') return { tone: 'ok', text: action === 'unlink' ? '연결을 해제했습니다.' : '인계 완료로 기록했습니다.' }
  return OUTCOMES[outcomeOf(pairId, itemIds, items)]
}

export function linkNotice(sent: Sent, itemIds: [string, string], items: LostItem[] | undefined): Notice {
  if ('message' in sent) return { tone: 'error', text: sent.message }
  const done = sent.kind === 'done'
  const [lost, found] = itemIds.map((id) => items?.find((item) => item.item_id === id))
  if (!lost || !found) return done ? { tone: 'warn', text: '연결 요청은 처리됐지만 지금 상태를 확인하지 못했습니다.', again: 'read' } : { ...OUTCOMES.UNKNOWN, again: 'link' }
  if (partnerOf([found], lost)) return done ? { tone: 'ok', text: '두 신고를 연결했습니다.' } : { tone: 'warn', text: '두 신고가 연결된 상태입니다.' }
  if (isPaired(lost) || isPaired(found)) return { tone: 'warn', text: '고른 신고가 다른 신고와 연결된 상태입니다.' }
  if (done) return { tone: 'warn', text: '연결 요청은 처리됐지만 지금은 연결 전 상태입니다. 그사이 해제됐을 수 있습니다.' }
  return { tone: 'warn', text: '연결 결과를 확인하지 못했습니다. 지금은 연결 전 상태입니다. 다시 확인을 누르면 같은 요청을 한 번 더 보냅니다.', again: 'link' }
}

const KOREA_MS = 9 * 60 * 60 * 1000
export const koreaNow = (now: number) => new Date(now + KOREA_MS).toISOString().slice(0, 16)

export type Handover = { checked: boolean; method: string; at: string }
export function handoverOf({ checked, method, at }: Handover, now: number) {
  const time = Date.parse(`${at}+09:00`)
  if (!checked) return { problem: '본인 확인을 마친 뒤 체크해 주세요.' }
  if (!method.trim() || method.trim().length > 500) return { problem: '인계 방법과 장소를 500자 안으로 입력해 주세요.' }
  if (Number.isNaN(time)) return { problem: '인계 시각을 입력해 주세요.' }
  if (time > now) return { problem: '인계 시각은 지금보다 늦을 수 없습니다.' }
  return { body: { is_identity_checked: true, method: method.trim(), handed_over_at: new Date(time).toISOString() } }
}

const CHANGED = '로그인이 바뀌어 이전 화면을 닫았습니다. 다시 확인해 주세요.'
const NO_READ = '분실물을 볼 권한이 없습니다.'
const NO_WRITE = '분실물을 처리할 권한이 없어 보내지 않았습니다.'
const isForbidden = (e: unknown) => e instanceof ApiError && e.status === 403

type Guarded = { operator?: Operator; error?: string }

export function createGuard() {
  const listeners = new Set<() => void>()
  let state: Guarded = {}
  let visit = 0
  let busy = false

  const set = (next: Guarded) => {
    state = next
    listeners.forEach((listener) => listener())
  }
  const close = (error: string) => {
    visit += 1
    set({ error })
  }

  async function check(): Promise<Operator | undefined> {
    const mine = visit
    const token = getToken()
    let operator: Operator
    try {
      operator = await request<Operator>('GET', '/auth/me')
    } catch (e) {
      if (mine !== visit) return undefined
      if (!isForbidden(e)) throw e
      close(messageOf(e))
      return undefined
    }
    if (mine !== visit) return undefined
    if (getToken() !== token || (state.operator && state.operator.operator_id !== operator.operator_id)) close(CHANGED)
    else if (!operator.permissions.includes('CASE_READ')) {
      close(NO_READ)
      window.dispatchEvent(new Event('moata-lost-items-denied'))
    } else {
      set({ operator })
      return operator
    }
    return undefined
  }

  async function send(path: string, body: unknown, newKey?: () => string): Promise<Sent> {
    let operator: Operator | undefined
    try {
      operator = await check()
    } catch (e) {
      return { kind: 'blocked', message: `로그인과 권한을 확인하지 못해 보내지 않았습니다. ${messageOf(e)}` }
    }
    if (!operator) return { kind: 'gone' }
    if (!operator.permissions.includes('CASE_WRITE')) return { kind: 'blocked', message: NO_WRITE }
    const mine = visit
    try {
      await request('POST', path, body, newKey?.())
      return { kind: mine === visit ? 'done' : 'gone' }
    } catch (e) {
      if (mine !== visit) return { kind: 'gone' }
      return e instanceof ApiError && e.status >= 400 && e.status < 500 ? { kind: 'refused', status: e.status, message: e.message } : { kind: 'unknown' }
    }
  }

  return {
    read: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => void listeners.delete(listener)
    },
    check,
    async enter() {
      visit += 1
      const mine = visit
      set({})
      await check().catch((e) => mine === visit && set({ error: messageOf(e) }))
    },
    leave() {
      visit += 1
    },
    async look<T>(job: () => Promise<T>): Promise<T | undefined> {
      const mine = visit
      try {
        const data = await job()
        return mine === visit ? data : undefined
      } catch (e) {
        if (mine !== visit) return undefined
        if (!isForbidden(e)) throw e
        close(messageOf(e))
        return undefined
      }
    },
    async post(path: string, body: unknown, newKey?: () => string): Promise<Sent> {
      if (busy) return { kind: 'gone' }
      busy = true
      try {
        return await send(path, body, newKey)
      } finally {
        busy = false
      }
    },
  }
}
export type Guard = ReturnType<typeof createGuard>
