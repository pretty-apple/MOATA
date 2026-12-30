import { useEffect, useRef, useState, useSyncExternalStore, type FormEvent, type ReactNode } from 'react'
import { ApiError, getToken, request, type Operator } from '../api/client.ts'
import { pagePath, type Page } from '../api/customers.ts'
import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Badge, Facts, Failed, Filter, Icon, List, Period, Table } from '../components.tsx'
import { label, time } from '../labels.ts'

type Evidence = { type?: string; id?: string; summary?: string }
type Signal = { signal_id: string; target_type: string | null; target_id: string | null; reason: string; status: string; raised_at: string; evidence: Evidence[] }
type Sanction = {
  sanction_id: string; source_type: string; target_type: string; target_id: string; action: string; status: string; reason: string | null
  signal_id: string | null; operator_id: string | null; starts_at: string | null; ends_at: string | null
}
type Appeal = {
  appeal_id: string; sanction_id: string; customer_id: string | null; grounds: string; status: string
  received_at: string; reviewer_id: string | null; decided_at: string | null
}
type Names = Record<string, string>
type Sent = { path: string; body: Record<string, string | undefined>; key: string; done: string }
type Access = { operator: Operator; canWrite: boolean }

// 공통 표시의 ACTIVE는 '이용 중'이라 제재에 맞지 않는다
const TARGETS: Names = { CUSTOMER: '승객', DRIVER: '기사' }
const SIGNALS: Names = { NEW: '검토 대기', DISMISSED: '혐의 없음', ACTIONED: '조치함' }
const ACTIONS: Names = { WARNING: '경고', SUSPENSION: '기간 정지', CALL_LIMIT: '호출 제한' }
const SANCTIONS: Names = { ISSUED: '경고 등록', ACTIVE: '적용 중', EXPIRED: '기간 끝남', REVOKED: '철회됨' }
const APPEALS: Names = { RECEIVED: '심사 대기', UPHELD: '원조치 유지', OVERTURNED: '인용 · 조치 철회' }
/** 입력 폼에서 고르는 코드의 이름 */
const CHOICES: Names = { ...TARGETS, ...SIGNALS, ...ACTIONS, ...APPEALS }

const messageOf = (e: unknown) => (e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
const isInForce = (s: Sanction) => s.status === 'ISSUED' || s.status === 'ACTIVE'
const nameOf = (names: Names, code: string) => names[code] ?? code
const targetOf = (item: { target_type: string | null; target_id: string | null }) => (item.target_type ? `${nameOf(TARGETS, item.target_type)} · ${item.target_id}` : '-')

/** 기사 기간 정지는 등록된 기록만 보인다. 지금 운행이 막혀 있다는 뜻으로 읽히지 않게 한다. */
const isDriverSuspension = (s: { target_type: string | null; action: string }) =>s.target_type === 'DRIVER' && s.action === 'SUSPENSION'
const actionOf = (s: Sanction) => (isDriverSuspension(s) ? '기간 정지 등록 기록' : nameOf(ACTIONS, s.action))
const statusOf = (s: Sanction) => (isDriverSuspension(s) && s.status === 'ACTIVE' ? '등록됨' : nameOf(SANCTIONS, s.status))

function Select({ name, title, names, first = '' }: { name: string; title: string; names: Names; first?: string }) {
  return (
    <label>
      {title}
      <select name={name} defaultValue={first}>
        <option value="">전체</option>
        {Object.entries(names).map(([code, text]) => <option key={code} value={code}>{text}</option>)}
      </select>
    </label>
  )
}

/** 하나만 읽는 조건이 없는 징후는, 화면에 보이는 초 단위 시각으로 목록을 좁혀 다시 찾는다. */
function within(at: string) {
  return new URLSearchParams({ size: '100', from: at, to: new Date(Date.parse(at) + 1000).toISOString() })
}

// --- 보내기

/** 한 곳(징후, 조치, 이의 신청 하나)에서 보낸 제출. sent는 보내는 순간부터 서버의 답을 받을 때까지 있고, isLost는 답을 받지 못했다는 뜻이다. */
type Draft = { sent: Sent | null; isLost: boolean; busy: boolean; error: string; notice: string; saved: number; turn: number }

const IDLE: Draft = { sent: null, isLost: false, busy: false, error: '', notice: '', saved: 0, turn: 0 }
const DIRECT = '제재 직접 등록'
/** 서버가 처리하지 않았다고 답한 상태. 그 밖의 응답과 시간 초과는 처리됐는지 알 수 없다. */
const REFUSED = [400, 401, 403, 404, 409, 422]

// 목록이나 다른 메뉴로 옮겨도 보낸 본문과 키가 남도록 화면 밖의 메모리에 둔다. 브라우저에는 저장하지 않는다
const drafts = new Map<string, Draft>()
const watchers = new Set<() => void>()
let owner = getToken() // drafts를 만든 로그인. 로그인할 때마다 토큰이 달라진다
let version = 0
let turns = 0

function watch(notify: () => void) {
  watchers.add(notify)
  return () => {
    watchers.delete(notify)
  }
}

/** 다시 로그인했거나 계정이 바뀌면 앞 로그인의 제출을 지운다. */
function forgetOthers() {
  if (owner === getToken()) return
  owner = getToken()
  drafts.clear()
}

const draftAt = (place: string): Draft => (owner === getToken() && drafts.get(place)) || IDLE

function put(place: string, change: Partial<Draft>) {
  drafts.set(place, { ...draftAt(place), ...change })
  version += 1
  watchers.forEach((notify) => notify())
}

/** 목록과 열린 상세를 다시 읽게 한다. 읽은 결과로 보낸 제출을 지우지는 않는다. */
function reload(place: string) {
  turns += 1
  put(place, { turn: draftAt(place).turn + 1 })
}

/** 끝난 제출의 안내만 지운다. */
function dismiss(place: string) {
  const { sent, error, notice } = draftAt(place)
  if (!sent && (error || notice)) put(place, { error: '', notice: '' })
}

/** 결과를 모르는 제출은 본문과 키를 그대로 두었다가 사람이 다시 보낸다. 새 키로 보내면 같은 처리를 두 번 요청하게 된다. */
async function deliver(place: string, sent: Sent) {
  forgetOthers()
  if (draftAt(place).busy) return
  const token = getToken()
  put(place, { sent, busy: true, error: '', notice: '' }) // 답을 기다리는 사이 화면이 바뀌어도 남는다
  let result: Partial<Draft>
  let isChanged = true
  try {
    await request('POST', sent.path, sent.body, sent.key)
    result = { sent: null, isLost: false, notice: sent.done, saved: draftAt(place).saved + 1 }
  } catch (e) {
    const status = e instanceof ApiError ? e.status : 0
    result = { error: messageOf(e), ...(REFUSED.includes(status) ? { sent: null, isLost: false } : { isLost: true }) }
    isChanged = status === 409 // 다른 운영자가 먼저 처리했을 수 있다. 서버가 준 이유는 그대로 둔다
  }
  if (token !== getToken()) return forgetOthers() // 늦게 온 답을 다음 로그인의 화면에 남기지 않는다
  put(place, { ...result, busy: false })
  if (isChanged) reload(place)
}

/** refresh는 읽은 값을 쓰기 직전에 isLatest를 확인한다. 먼저 시작한 조회가 늦게 와서 더 새로운 상태를 되돌리지 않게 한다. */
function useSubmit(place: string, refresh?: (isLatest: () => boolean) => Promise<void>) {
  const draft = useSyncExternalStore(watch, () => draftAt(place))
  const [read, setRead] = useState({ turn: 0, error: '' })
  const latest = useRef(refresh)
  useEffect(() => {
    latest.current = refresh
  })
  // 화면을 떠난 사이 답이 왔으면 목록에서 받은 값이 옛것일 수 있어, 다시 열 때도 한 번 읽는다
  useEffect(() => {
    if (!draft.turn) return
    let current = true
    const token = getToken()
    // 다음 조회가 정해지면 화면이 다시 그려지기 전에도 이 조회는 옛것이다
    const isLatest = () => current && token === getToken() && draftAt(place).turn === draft.turn
    const finish = (error: string) => {
      if (isLatest()) setRead({ turn: draft.turn, error })
    }
    Promise.resolve(latest.current?.(isLatest)).then(() => finish(''), (e) => finish(messageOf(e)))
    return () => {
      current = false
    }
  }, [place, draft.turn])
  useEffect(() => () => dismiss(place), [place])

  return {
    place, draft,
    readError: read.turn === draft.turn ? read.error : '',
    busy: draft.busy, saved: draft.saved, reads: read.turn,
    // 다시 읽지 못했으면 폼이 옛 상태를 보고 있을 수 있어, 읽을 때까지 새로 보내지 못하게 한다
    isLocked: draft.busy || !!draft.sent || draft.turn > read.turn || !!read.error,
    submit: (path: string, body: Sent['body'], done: string) => {
      if (!draftAt(place).sent) void deliver(place, { path, body, done, key: crypto.randomUUID() })
    },
  }
}
type Sending = ReturnType<typeof useSubmit>

function useItem<T>(place: string, first: T, find: (isLatest: () => boolean) => Promise<T | undefined>) {
  const [item, setItem] = useState(first)
  const sending = useSubmit(place, async (isLatest) => {
    const found = await find(isLatest)
    if (found && isLatest()) setItem(found)
  })
  return { item, sending }
}

/** 이의는 하나만 읽는 조건이 없어 그 제재의 이의를 찾을 때까지 쪽을 넘긴다. 마지막 쪽까지 없거나 더 새로운 조회가 시작되면 멈춘다. */
async function findAppeal({ appeal_id, sanction_id }: Appeal, isLatest: () => boolean): Promise<Appeal | undefined> {
  const query = new URLSearchParams({ size: '100', sanction_id }).toString()
  for (let page = 1; isLatest(); page += 1) {
    const { items, size, total_count } = await request<Page<Appeal>>('GET', pagePath('/appeals', query, page))
    const found = items.find((one) => one.appeal_id === appeal_id)
    if (found) return found
    if (!items.length || page * size >= total_count) throw new ApiError(404, '이 이의 신청을 찾을 수 없습니다.')
  }
}

/** 처리한 것이 있을 때마다 달라진다. 목록의 key에 넣어 다시 읽게 한다. */
const useChanges = () => useSyncExternalStore(watch, () => turns)

const FIELDS: Names = {
  decision: '결정', evidence: '검토 근거', user_reason: '안내 사유', ends_at: '정지 종료', signal_id: '징후 ID', target_type: '대상', target_id: '대상 ID',
  action: '조치', reason: '조치 사유', sanction_id: '제재 ID', grounds: '이의 사유', result_reason: '재심 근거',
}
/** 다시 보낼 내용을 사람이 알아보게 한 줄로 적는다. */
const summaryOf = ({ path, body }: Sent) => Object.entries(body).map(([field, value = '']) => {
  const name = path.endsWith('/revocation') ? '철회 사유' : FIELDS[field]
  return `${name}: ${field === 'ends_at' ? time(value) : ['decision', 'action', 'target_type'].includes(field) ? nameOf(CHOICES, value) : value}`
}).join(' · ')

function Outcome({ place, draft, readError = '' }: { place: string; draft: Draft; readError?: string }) {
  const { sent, isLost, busy, error, notice } = draft
  return (
    <>
      {notice && <p role="status" className="ok">{notice}</p>}
      {error && <p role="alert" className="error">{error}</p>}
      {readError && (
        <div className="failed">
          <p role="alert" className="error">최신 상태를 읽지 못했습니다. {readError}</p>
          {/* 답을 잃은 제출이 있으면 아래의 '최신 상태 확인'이 같은 일을 한다 */}
          {!sent && <button type="button" className="soft" onClick={() => reload(place)}>최신 상태 다시 읽기</button>}
        </div>
      )}
      {sent && isLost && (
        <div className="warn">
          <p>처리됐는지 확인하지 못했습니다. 다시 보내도 두 번 처리되지 않습니다.</p>
          <p>보낸 내용: {summaryOf(sent)}</p>
          <p>최신 상태가 그대로여도 늦게 처리될 수 있습니다. 다시 보내 답을 받아야 끝납니다.</p>
          <div className="row">
            <button type="button" disabled={busy} onClick={() => void deliver(place, sent)}>같은 내용으로 다시 보내기</button>
            <button type="button" className="soft" disabled={busy} onClick={() => reload(place)}>최신 상태 확인</button>
          </div>
        </div>
      )}
    </>
  )
}

/** 상세를 떠난 뒤의 제출. 처리된 징후는 검토 대기 목록에서 빠져 상세를 다시 열 수 없으므로 여기서 이어 간다. */
function Submissions({ except }: { except?: string }) {
  useSyncExternalStore(watch, () => version)
  if (owner !== getToken()) return null
  return [...drafts].filter(([place, { sent, error, notice }]) => place !== except && (sent || error || notice)).map(([place, draft]) => (
    <section key={place} className="card narrow">
      <h2><Icon name="history" />{place}</h2>
      {draft.busy && <p role="status">보낸 결과를 기다리고 있습니다.</p>}
      <Outcome place={place} draft={draft} />
      {!draft.sent && <button type="button" className="soft" onClick={() => dismiss(place)}>닫기</button>}
    </section>
  ))
}

// --- 입력

function Radios({ title, codes, value, disabled, onChange }: { title: string; codes: string[]; value: string; disabled: boolean; onChange: (code: string) => void }) {
  return (
    <fieldset disabled={disabled}>
      <legend>{title}</legend>
      <div className="segment">
        {codes.map((code) => (
          <label key={code} className="check"><input type="radio" name={title} checked={value === code} onChange={() => onChange(code)} />{nameOf(CHOICES, code)}</label>
        ))}
      </div>
    </fieldset>
  )
}

function Words({ title, value, disabled, onChange }: { title: string; value: string; disabled: boolean; onChange: (value: string) => void }) {
  return <label>{title}<textarea rows={3} maxLength={2000} required value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)} /></label>
}

function EndsAt({ value, disabled, onChange }: { value: string; disabled: boolean; onChange: (value: string) => void }) {
  return (
    <label>
      정지 종료 시각 (한국 시간)
      <input type="datetime-local" max="9999-12-30T00:00" required value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)} />
    </label>
  )
}

function DriverNote() {
  return <p className="warn">기사의 기간 정지는 기록으로 남깁니다. 배차가 실제로 막혔는지는 이 화면에서 알 수 없으니 배차 담당에게 확인하세요.</p>
}

const endOf = (action: string, value: string) => (action === 'SUSPENSION' ? { ends_at: new Date(`${value}+09:00`).toISOString() } : {})

/** 글 하나만 받는 제출. 철회와 대리 접수가 쓴다. */
function WordsForm({ title, field, button, warning, sending, onSend }: {
  title: string; field: string; button: string; warning: string; sending: Sending; onSend: (words: string) => void
}) {
  const [words, setWords] = useState('')
  function send(event: FormEvent) {
    event.preventDefault()
    onSend(words.trim())
  }
  return (
    <form className="card narrow decision" onSubmit={send}>
      <h2><Icon name="receipt" />{title}</h2>
      <Words title={field} value={words} disabled={sending.isLocked} onChange={setWords} />
      <p className="sub">{warning}</p>
      <button disabled={sending.isLocked || !words.trim()}>{sending.busy ? '저장하고 있어요' : button}</button>
    </form>
  )
}

// --- 목록과 상세

function useDetail<T>() {
  const [chosen, setChosen] = useState<T>()
  const opener = useRef<HTMLButtonElement>(null)
  const list = useRef<HTMLElement>(null)

  function openDetail(item: T, button: HTMLButtonElement) {
    opener.current = button
    setChosen(item)
  }

  useEffect(() => {
    if (chosen !== undefined || !opener.current) return
    // 처리한 뒤에는 목록을 새로 읽어 눌렀던 단추가 없다. 그때는 목록으로 초점을 옮긴다
    const target = opener.current.isConnected ? opener.current : list.current
    target?.focus()
    opener.current = null
  }, [chosen])

  return { chosen, list, openDetail, onBack: () => setChosen(undefined) }
}

/** below는 카드 아래에 따로 놓는 처리 결과와 입력 폼이다. */
function Detail({ icon, title, onBack, children, below }: { icon: string; title: string; onBack: () => void; children: ReactNode; below?: ReactNode }) {
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    heading.current?.focus()
  }, [])
  return (
    <>
      <button className="link back" onClick={onBack}><Icon name="next" />목록으로</button>
      <div className="columns">
        <section className="card narrow">
          <h2 ref={heading} tabIndex={-1}><Icon name={icon} />{title}</h2>
          {children}
        </section>
        <div>{below}</div>
      </div>
    </>
  )
}

// --- 이상 징후 (O15)

function Signals({ canWrite }: Access) {
  const { query, turn, onSearch } = useSearch('status=NEW')
  const { chosen, list, openDetail, onBack } = useDetail<Signal>()
  const changes = useChanges()
  return (
    <>
      {/* 상세를 보는 동안 목록을 가리기만 해서, 돌아왔을 때 조건과 쪽이 그대로다. 처리한 것이 있으면 목록을 다시 읽는다 */}
      <div hidden={!!chosen}>
        <Submissions />
        <Filter onSearch={onSearch}>
          <Select name="status" title="상태" names={SIGNALS} first="NEW" />
          <Select name="target_type" title="대상" names={TARGETS} />
          <label>대상 ID<input name="target_id" maxLength={50} autoComplete="off" /></label>
          <Period />
        </Filter>
        <section className="card" ref={list} tabIndex={-1}>
          <List<Signal>
            key={`${turn}-${changes}`}
            path="/signals"
            title="이상 징후 목록"
            icon="warn"
            query={query}
            columns={{
              '징후 ID': (s) => <button key={s.signal_id} className="link" onClick={(e) => openDetail(s, e.currentTarget)}>{s.signal_id}</button>,
              대상: targetOf,
              사유: (s) => s.reason || '-',
              상태: (s) => <Badge code={s.status} text={nameOf(SIGNALS, s.status)} />,
              발생: (s) => time(s.raised_at),
            }}
          />
        </section>
      </div>
      {chosen && <SignalDetail first={chosen} canWrite={canWrite} onBack={onBack} />}
    </>
  )
}

function SignalDetail({ first, canWrite, onBack }: { first: Signal; canWrite: boolean; onBack: () => void }) {
  const query = within(first.raised_at)
  if (first.target_type && first.target_id) {
    query.set('target_type', first.target_type)
    query.set('target_id', first.target_id)
  }
  const { item, sending } = useItem(`징후 ${first.signal_id} 판단`, first, async () => (
    (await request<Page<Signal>>('GET', `/signals?${query}`)).items.find((one) => one.signal_id === first.signal_id)
  ))
  return (
    <Detail
      icon="warn"
      title="징후 상세"
      onBack={onBack}
      below={(
        <>
          <Outcome {...sending} />
          {item.status !== 'NEW' ? <p className="sub">판단이 끝난 징후입니다. 조치 내용은 제재 이력에서 확인합니다.</p>
            : canWrite ? <DecisionForm signal={item} sending={sending} />
              : <p className="sub">판단은 관리자만 할 수 있습니다.</p>}
        </>
      )}
    >
      <div className="quote"><span>검토 사유</span><strong>{item.reason || '-'}</strong></div>
      <Facts items={{
        '징후 ID': item.signal_id,
        대상: targetOf(item),
        상태: <span role="status">{nameOf(SIGNALS, item.status)}</span>,
        발생: time(item.raised_at),
      }} />
      <h2>근거</h2>
      <Table<Evidence>
        name="근거"
        icon="receipt"
        items={item.evidence}
        columns={{
          종류: (e) => label(e.type ?? null),
          ID: (e) => e.id ?? '-',
          내용: (e) => e.summary ?? '-',
        }}
      />
      {item.target_type && item.target_id && (
        <p><a href={`#moderation/sanctions?${new URLSearchParams({ target_type: item.target_type, target_id: item.target_id })}`}>이 대상의 제재 이력 보기</a></p>
      )}
    </Detail>
  )
}

/** 혐의 없음, 경고, 기간 정지를 요청 한 번으로 끝낸다. 조치도 서버가 함께 등록하므로 제재 등록을 따로 부르지 않는다. */
function DecisionForm({ signal, sending }: { signal: Signal; sending: Sending }) {
  const [decision, setDecision] = useState('DISMISSED')
  const [evidence, setEvidence] = useState('')
  const [reason, setReason] = useState('')
  const [until, setUntil] = useState('')
  const isAction = decision !== 'DISMISSED'
  const isReady = !!evidence.trim() && (!isAction || !!reason.trim()) && (decision !== 'SUSPENSION' || !!until)

  function send(event: FormEvent) {
    event.preventDefault()
    const body = { decision, evidence: evidence.trim(), ...(isAction && { user_reason: reason.trim() }), ...endOf(decision, until) }
    sending.submit(`/signals/${encodeURIComponent(signal.signal_id)}/decisions`, body, '판단을 저장했습니다.')
  }
  return (
    <form className="card narrow decision" onSubmit={send}>
      <h2><Icon name="shield" />판단</h2>
      <Radios title="결정" codes={['DISMISSED', 'WARNING', 'SUSPENSION']} value={decision} disabled={sending.isLocked} onChange={setDecision} />
      <Words title="검토 근거 (운영자만 봅니다)" value={evidence} disabled={sending.isLocked} onChange={setEvidence} />
      {isAction && <Words title="회원에게 보여 줄 안내 사유" value={reason} disabled={sending.isLocked} onChange={setReason} />}
      {isAction && <p className="sub">안내 사유에는 신고한 사람을 알 수 있는 내용을 적지 마세요.</p>}
      {decision === 'SUSPENSION' && <EndsAt value={until} disabled={sending.isLocked} onChange={setUntil} />}
      {isDriverSuspension({ target_type: signal.target_type, action: decision }) && <DriverNote />}
      <button className={decision === 'SUSPENSION' ? 'danger' : undefined} disabled={sending.isLocked || !isReady}>{sending.busy ? '저장하고 있어요' : '판단 저장'}</button>
    </form>
  )
}

// --- 제재 이력

function SanctionFacts({ sanction }: { sanction: Sanction }) {
  return (
    <>
      <Facts items={{
        '제재 ID': sanction.sanction_id,
        대상: targetOf(sanction),
        조치: actionOf(sanction),
        상태: <span role="status">{statusOf(sanction)}</span>,
        사유: sanction.reason,
        시작: time(sanction.starts_at),
        종료: time(sanction.ends_at),
        '등록 경로': label(sanction.source_type),
        '징후 ID': sanction.signal_id,
        '운영자 ID': sanction.operator_id,
      }} />
      {isDriverSuspension(sanction) && <p className="sub">기사 기간 정지는 등록된 기록입니다. 지금 운행이 제한되어 있는지는 이 화면에서 알 수 없습니다.</p>}
    </>
  )
}

function Sanctions({ given, canWrite }: Access & { given: URLSearchParams }) {
  const type = given.get('target_type') ?? ''
  const target = { type: Object.hasOwn(TARGETS, type) ? type : '', id: given.get('target_id')?.trim() ?? '' }
  const first = new URLSearchParams()
  if (target.type) first.set('target_type', target.type)
  if (target.id) first.set('target_id', target.id)
  const { query, turn, onSearch } = useSearch(first.toString())
  const { chosen, list, openDetail, onBack } = useDetail<Sanction>()
  const changes = useChanges()
  return (
    <>
      <div hidden={!!chosen}>
        <Submissions except={canWrite ? DIRECT : undefined} />
        <Filter onSearch={onSearch}>
          <Select name="action" title="조치" names={ACTIONS} />
          <Select name="status" title="상태" names={{ ...SANCTIONS, ACTIVE: '적용 중·등록됨' }} />
          <Select name="target_type" title="대상" names={TARGETS} first={target.type} />
          <label>대상 ID<input name="target_id" maxLength={50} autoComplete="off" defaultValue={target.id} /></label>
          <Period />
        </Filter>
        <section className="card" ref={list} tabIndex={-1}>
          <List<Sanction>
            key={`${turn}-${changes}`}
            path="/sanctions"
            title="제재 이력"
            icon="shield"
            query={query}
            columns={{
              '제재 ID': (s) => <button key={s.sanction_id} className="link" onClick={(e) => openDetail(s, e.currentTarget)}>{s.sanction_id}</button>,
              대상: targetOf,
              조치: actionOf,
              상태: (s) => <Badge code={s.status} text={statusOf(s)} />,
              사유: (s) => s.reason ?? '-',
              시작: (s) => time(s.starts_at),
              종료: (s) => time(s.ends_at),
            }}
          />
        </section>
        {canWrite && <DirectRegistration />}
      </div>
      {chosen && <SanctionDetail first={chosen} canWrite={canWrite} onBack={onBack} />}
    </>
  )
}

const sanctionPath = (sanctionId: string) => `/sanctions?${new URLSearchParams({ sanction_id: sanctionId })}`

function SanctionDetail({ first, canWrite, onBack }: { first: Sanction; canWrite: boolean; onBack: () => void }) {
  const { item, sending } = useItem(`조치 ${first.sanction_id} 처리`, first, async () => (
    (await request<Page<Sanction>>('GET', sanctionPath(first.sanction_id))).items.find((one) => one.sanction_id === first.sanction_id)
  ))
  const ofThis = new URLSearchParams({ sanction_id: item.sanction_id }).toString()
  return (
    <Detail
      icon="shield"
      title="제재 상세"
      onBack={onBack}
      below={(
        <>
          <Outcome {...sending} />
          <section className="card">
            <List<Appeal>
              key={sending.reads}
              path="/appeals"
              title="이의 신청"
              icon="receipt"
              query={ofThis}
              columns={{
                접수: (a) => time(a.received_at),
                상태: (a) => <Badge code={a.status} text={nameOf(APPEALS, a.status)} />,
                내용: (a) => a.grounds,
                결정: (a) => time(a.decided_at),
              }}
            />
          </section>
          {canWrite && isInForce(item) && (
            <div className="columns" key={sending.saved}>
              {item.source_type === 'MANUAL' && (
                <WordsForm
                  title="조치 철회" field="철회 사유" button="조치 철회" warning="원래 기록은 남고, 이 조치만 바로 끝납니다." sending={sending}
                  onSend={(reason) => sending.submit(`/sanctions/${encodeURIComponent(item.sanction_id)}/revocation`, { reason }, '조치를 철회했습니다.')}
                />
              )}
              <WordsForm
                title="이의 대신 접수" field="고객이 말한 이의 사유" button="이의 접수" warning="접수만으로 제한이 풀리지는 않습니다." sending={sending}
                onSend={(grounds) => sending.submit('/appeals', { sanction_id: item.sanction_id, grounds }, '이의를 접수했습니다.')}
              />
            </div>
          )}
        </>
      )}
    >
      <SanctionFacts sanction={item} />
      <p><a href={`#moderation/appeals?${ofThis}`}>이 제재의 이의 신청 보기</a></p>
    </Detail>
  )
}

/** 징후 화면의 판단과 별개다. 이미 판단한 징후라면 서버가 거절한다. 알릴 것이 있으면 펼쳐 둔다. */
function DirectRegistration() {
  const sending = useSubmit(DIRECT)
  const { sent, error, notice } = sending.draft
  return (
    <details open={!!(sent || error || notice)}>
      <summary>{DIRECT}</summary>
      <p className="sub">징후 화면에서 판단하면 조치도 함께 등록됩니다. 징후 ID와 대상을 직접 적어 따로 등록할 때만 씁니다.</p>
      <Outcome {...sending} />
      <DirectForm key={sending.saved} sending={sending} />
    </details>
  )
}

function DirectForm({ sending }: { sending: Sending }) {
  const [signalId, setSignalId] = useState('')
  const [targetType, setTargetType] = useState('CUSTOMER')
  const [targetId, setTargetId] = useState('')
  const [action, setAction] = useState('WARNING')
  const [reason, setReason] = useState('')
  const [until, setUntil] = useState('')
  const isReady = !!signalId.trim() && !!targetId.trim() && !!reason.trim() && (action !== 'SUSPENSION' || !!until)

  function send(event: FormEvent) {
    event.preventDefault()
    const body = { signal_id: signalId.trim(), target_type: targetType, target_id: targetId.trim(), action, reason: reason.trim(), ...endOf(action, until) }
    sending.submit('/sanctions', body, '제재를 등록했습니다.')
  }
  return (
    <form className="card narrow decision" onSubmit={send}>
      <h2><Icon name="shield" />{DIRECT}</h2>
      <label>징후 ID<input maxLength={50} required value={signalId} disabled={sending.isLocked} onChange={(e) => setSignalId(e.target.value)} /></label>
      <Radios title="대상" codes={['CUSTOMER', 'DRIVER']} value={targetType} disabled={sending.isLocked} onChange={setTargetType} />
      <label>대상 ID<input maxLength={50} required value={targetId} disabled={sending.isLocked} onChange={(e) => setTargetId(e.target.value)} /></label>
      <Radios title="조치" codes={['WARNING', 'SUSPENSION']} value={action} disabled={sending.isLocked} onChange={setAction} />
      <Words title="조치 사유 (운영자만 봅니다)" value={reason} disabled={sending.isLocked} onChange={setReason} />
      {action === 'SUSPENSION' && <EndsAt value={until} disabled={sending.isLocked} onChange={setUntil} />}
      {isDriverSuspension({ target_type: targetType, action }) && <DriverNote />}
      <button className={action === 'SUSPENSION' ? 'danger' : undefined} disabled={sending.isLocked || !isReady}>{sending.busy ? '저장하고 있어요' : '제재 등록'}</button>
    </form>
  )
}

// --- 이의 신청과 재심 (O16)

/** 승객과 기사 모두 제재 ID 하나로 찾는다. 조회 실패와 없는 제재를 나눠 알린다. */
function Original({ sanctionId, onFound }: { sanctionId: string; onFound: (sanction: Sanction) => void }) {
  const { data, error, retry } = useFetch<Page<Sanction>>(sanctionPath(sanctionId))
  const sanction = data?.items.find((one) => one.sanction_id === sanctionId)
  useEffect(() => {
    if (sanction) onFound(sanction)
  }, [sanction, onFound])
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">원조치를 불러오고 있어요</p>
  if (sanction) return <SanctionFacts sanction={sanction} />
  return (
    <>
      <Facts items={{ '제재 ID': sanctionId }} />
      <p role="status">해당 제재 ID의 원조치를 찾을 수 없습니다.</p>
    </>
  )
}

function Appeals({ given, operator, canWrite }: Access & { given: URLSearchParams }) {
  const sanctionId = given.get('sanction_id')?.trim() ?? ''
  // 제재 상세에서 넘어오면 그 제재의 이의를 상태와 관계없이 모두 보인다
  const status = sanctionId ? '' : 'RECEIVED'
  const { query, turn, onSearch } = useSearch(sanctionId ? new URLSearchParams({ sanction_id: sanctionId }).toString() : 'status=RECEIVED')
  const { chosen, list, openDetail, onBack } = useDetail<Appeal>()
  const changes = useChanges()
  return (
    <>
      <div hidden={!!chosen}>
        <Submissions />
        <Filter onSearch={onSearch}>
          <Select name="status" title="상태" names={APPEALS} first={status} />
          <label>제재 ID<input name="sanction_id" maxLength={50} autoComplete="off" defaultValue={sanctionId} /></label>
          <Period />
        </Filter>
        <section className="card" ref={list} tabIndex={-1}>
          <List<Appeal>
            key={`${turn}-${changes}`}
            path="/appeals"
            title="이의 신청 목록"
            icon="receipt"
            query={query}
            columns={{
              '이의 ID': (a) => <button key={a.appeal_id} className="link" onClick={(e) => openDetail(a, e.currentTarget)}>{a.appeal_id}</button>,
              '제재 ID': (a) => a.sanction_id,
              '고객 ID': (a) => a.customer_id ?? '-',
              내용: (a) => a.grounds,
              상태: (a) => <Badge code={a.status} text={nameOf(APPEALS, a.status)} />,
              접수: (a) => time(a.received_at),
              결정: (a) => time(a.decided_at),
            }}
          />
        </section>
      </div>
      {chosen && <AppealDetail first={chosen} operator={operator} canWrite={canWrite} onBack={onBack} />}
    </>
  )
}

function AppealDetail({ first, operator, canWrite, onBack }: Access & { first: Appeal; onBack: () => void }) {
  const { item, sending } = useItem(`이의 신청 ${first.appeal_id} 재심`, first, (isLatest) => findAppeal(first, isLatest))
  // 다시 읽는 동안에도 앞에서 찾은 원조치를 남겨, 적던 재심 근거가 사라지지 않게 한다
  const [original, setOriginal] = useState<Sanction | null>(null)
  return (
    <Detail
      icon="receipt"
      title="이의 신청 상세"
      onBack={onBack}
      below={(
        <>
          <Outcome {...sending} />
          {item.status === 'RECEIVED' && (
            !canWrite ? <p className="sub">재심은 관리자만 할 수 있습니다.</p>
              : !original ? <p className="sub">원조치를 확인한 뒤 재심할 수 있습니다.</p>
                : original.operator_id === operator.operator_id ? <p className="warn">처음 조치한 담당자는 재심할 수 없습니다. 다른 관리자가 심사해야 합니다.</p>
                  : <ReviewForm appeal={item} sending={sending} />
          )}
        </>
      )}
    >
      <div className="quote"><span>신청 내용</span><strong>{item.grounds}</strong></div>
      <Facts items={{
        '이의 ID': item.appeal_id,
        '고객 ID': item.customer_id,
        상태: <span role="status">{nameOf(APPEALS, item.status)}</span>,
        접수: time(item.received_at),
        '검토자 ID': item.reviewer_id,
        결정: time(item.decided_at),
      }} />
      <h2>원조치</h2>
      <Original key={sending.reads} sanctionId={item.sanction_id} onFound={setOriginal} />
    </Detail>
  )
}

function ReviewForm({ appeal, sending }: { appeal: Appeal; sending: Sending }) {
  const [decision, setDecision] = useState('UPHELD')
  const [reason, setReason] = useState('')

  function send(event: FormEvent) {
    event.preventDefault()
    sending.submit(`/appeals/${encodeURIComponent(appeal.appeal_id)}/decisions`, { decision, result_reason: reason.trim() }, '재심 결과를 저장했습니다.')
  }
  return (
    <form className="card narrow decision" onSubmit={send}>
      <h2><Icon name="shield" />재심</h2>
      <Radios title="결정" codes={['UPHELD', 'OVERTURNED']} value={decision} disabled={sending.isLocked} onChange={setDecision} />
      <Words title="재심 근거" value={reason} disabled={sending.isLocked} onChange={setReason} />
      {decision === 'OVERTURNED' && <p className="warn">저장하면 원조치를 바로 철회합니다.</p>}
      <button disabled={sending.isLocked || !reason.trim()}>{sending.busy ? '저장하고 있어요' : '재심 저장'}</button>
    </form>
  )
}

// --- 화면

const TABS: { hash: string; name: string; view: (given: URLSearchParams, access: Access) => ReactNode }[] = [
  { hash: 'signals', name: '이상 징후', view: (_, access) => <Signals {...access} /> },
  { hash: 'sanctions', name: '제재 이력', view: (given, access) => <Sanctions given={given} {...access} /> },
  { hash: 'appeals', name: '이의 신청', view: (given, access) => <Appeals given={given} {...access} /> },
]

/** SANCTION_WRITE가 없으면 조회만 한다. 주소는 #moderation/탭?조건이고, 주소가 바뀌면 App이 화면을 새로 만든다. */
export default function Moderation({ id = '', operator }: { id?: string; operator: Operator }) {
  const [hash, search] = id.split('?')
  const tab = TABS.find((t) => t.hash === hash) ?? TABS[0]
  const canWrite = operator.permissions.includes('SANCTION_WRITE')
  useEffect(() => {
    forgetOthers()
    return forgetOthers // 로그아웃하면 토큰이 먼저 지워지므로 이 화면이 사라질 때 함께 지운다
  }, [])
  return (
    <>
      <h1>이상 징후·제재</h1>
      <p className="sub">{canWrite ? '징후를 검토해 조치하고, 이의 신청을 심사합니다.' : '이상 징후와 근거, 제재 이력, 이의 신청을 확인합니다. 이 화면에서는 조회만 할 수 있습니다.'}</p>
      <div className="tabs" role="group" aria-label="보기">
        {TABS.map((t) => <button key={t.hash} className="tab" aria-pressed={t === tab} onClick={() => { window.location.hash = `moderation/${t.hash}` }}>{t.name}</button>)}
      </div>
      {tab.view(new URLSearchParams(search), { operator, canWrite })}
    </>
  )
}
