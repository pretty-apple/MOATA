import { useCallback, useEffect, useId, useLayoutEffect, useReducer, useRef, useState, useSyncExternalStore, type FormEvent, type ReactNode } from 'react'
import { flushSync } from 'react-dom'
import { acceptReply, accessOf, actionsFor, casePath, createGate, createLatest, isReplyShown, isStale, messageOf, nextLoaded, nextLoading, nextSearch, readCase, readCases, readReply, updateReply, type CaseEvent, type CaseItem, type CasePage, type CaseScreen, type Gate, type LoadedCase, type Receive, type Reply, type ReplyCardData, type ReplyStatus, type Sender } from '../api/cases.ts'
import { ApiError, type Operator } from '../api/client.ts'
import { Back, Badge, Facts, Failed, Filter, Icon, Pages, Period, Table, Timeline, Title } from '../components.tsx'
import { label, time } from '../labels.ts'

type Field = { name: string; title: string; max: number; rows?: number }
type Send = (action: string, body: Record<string, unknown>, done: string) => Promise<boolean>

const CATEGORIES: Record<string, string> = {
  CALL: '호출', POOL: '동승', FARE: '요금', ACCOUNT: '계정', APPLICATION: '심사 신청',
  VEHICLE_MISMATCH: '차량 불일치', PASSENGER_DISCOMFORT: '승객 불편', EXTRA_CHARGE: '추가 요금', EARLY_DROPOFF: '조기 하차',
  LOST_ITEM: '분실물', FOUND_ITEM: '습득물',
}
const EVENTS: Record<string, string> = {
  ASSIGN: '담당 지정', LINK: '기록 연결', NOTE: '메모', NOTE_CORRECTION: '메모 정정', REPLY: '답변', RESOLVE: '완료', REOPEN: '재개',
}
const LINKS: Record<string, string> = { CALL: '호출', TRIP_PARTY: '운행 일행', ORDER: '주문', TRIP: '운행', DRIVER: '기사', RIDE: '탑승', SHARE: '분담금' }
const BOXES = [['OPEN', '미처리'], ['MINE', '내 문의'], ['UNASSIGNED', '담당 없음'], ['RESOLVED', '해결'], ['ALL', '전체']]
const ACTION_ICONS: Record<string, string> = { '내가 맡기': 'headset', '담당자 지정': 'people', 인수: 'people', 답변: 'share', 완료: 'check', 이관: 'swap', 재개: 'refresh' }
const PRIORITIES = ['NORMAL', 'HIGH', 'URGENT']
const REASON: Field = { name: 'reason', title: '사유', max: 500, rows: 2 }
const NOTE: Field = { name: 'note', title: '메모', max: 2000, rows: 4 }
const REPLY: Field = { name: 'body', title: '답변 내용', max: 2000, rows: 5 }
// 접수 응답의 QUEUED는 최초 접수 결과라, 다시 보내 받은 때에는 이미 발송됐을 수 있다
const REPLIES: Record<ReplyStatus['status'], string> = { QUEUED: '접수됨 (실제 발송 여부는 상태 새로고침으로 확인)', SENT: '보냄', FAILED: '보내지 못함' }
const REPLY_UNSEEN = '답변 접수 응답을 받았지만 화면에 표시하지 못해 확인을 끝내지 않았습니다. 문의가 다시 열리면 같은 내용으로 한 번 더 접수해 주세요. 중복으로 접수되지 않고, 그 전에는 다른 답변을 접수할 수 없어요.'

const options = (codes: string[]) => codes.map((code) => <option key={code} value={code}>{label(code)}</option>)
const categoryOptions = (codes: string[]) => codes.map((code) => <option key={code} value={code}>{CATEGORIES[code]}</option>)

/**
 * 들어올 때마다 로그인과 권한을 확인한다. App이 로그인할 때 받은 operator는 낡았을 수 있어 쓰지 않는다.
 * 목록과 상세를 오가는 동안은 이 화면이 유지돼 재시도 키를 이어 쓰고, 다른 메뉴로 나가거나 로그아웃하면 키와 본문도 함께 버린다.
 * 결과를 모르는 대리 접수와 답변만은 본문 없이 키와 검증값을 이 탭에 남겨, 같은 운영자가 같은 내용을 다시 입력하면 원래 키로 보낸다.
 */
export default function Cases({ id = '' }: { id?: string }) {
  const [gate] = useState(() => createGate())
  const { place, checking, open, error } = useSyncExternalStore(gate.subscribe, gate.read)
  useEffect(() => {
    void gate.enter(id)
    return gate.leave
  }, [gate, id])

  const waiting = <p aria-busy="true">로그인과 권한을 확인하고 있어요</p>
  if (place !== id) return waiting
  if (error) return <Failed message={error} retry={() => void gate.enter(id)} />
  if (!open) return waiting
  const { operator, sender, notice, receive, draining, round } = open
  if (!operator.permissions.includes('CASE_READ')) return <p role="alert" className="error">문의를 볼 권한이 없습니다.</p>
  return (
    <>
      {checking && waiting}
      {/* 보내기 전에 확인하는 동안은 가리기만 해서 입력을 지킨다. 로그인이나 권한이 바뀌면 새로 만들어 이전 내용과 입력을 버린다 */}
      <div key={accessOf(operator)} style={{ display: checking ? 'none' : 'contents' }}>
        {notice && <p role="alert" className="warn">{notice}</p>}
        {draining && <p role="status" className="warn">이전 요청이 아직 끝나지 않았어요. 끝나면 최신 내용을 다시 불러오고, 그때부터 새로 입력할 수 있어요.</p>}
        {/* 버린 요청이 끝나면(round) 그 전에 조회한 내용을 버리고 새로 조회한다 */}
        {id
          ? <CaseView key={`${id}/${round}`} id={id} operator={operator} sender={sender} gate={gate} draining={draining} />
          : <CaseList operator={operator} sender={sender} gate={gate} receive={receive} draining={draining} round={round} />}
      </div>
    </>
  )
}

/** 보내는 중인지 알려 준다. 이전 화면에서 보낸 요청이 남아 있었다면 끝난 뒤 이 화면을 다시 조회한다. */
function useSending(sender: Sender, refresh: () => void) {
  const busy = useSyncExternalStore(sender.subscribe, sender.isBusy)
  const inherited = useRef(busy)
  useEffect(() => {
    if (busy || !inherited.current) return
    inherited.current = false
    refresh()
  }, [busy, refresh])
  return busy
}

/** 화면이 사라졌는지 알려 준다. 늦게 끝난 저장이 새 로그인으로 조회를 일으키지 않게 한다. */
function useAlive() {
  const alive = useRef(false)
  useLayoutEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  return alive
}

type Columns = Record<string, (item: CaseItem) => ReactNode>

/** 문의 목록 조회. 공용 useFetch와 List는 실패의 종류를 알려 주지 않아, 403이면 화면과 키를 버리는 gate.look으로 따로 조회한다. */
function useCases(gate: Gate, query: string) {
  const [result, setResult] = useState<{ query: string; data?: CasePage; error?: string }>()
  const [latest] = useState(createLatest)
  const load = useCallback(() => {
    void latest.run(() => gate.look(() => readCases(query)), (next) => setResult({ ...next, query }))
  }, [gate, query, latest])
  useEffect(() => {
    load()
    return latest.cancel
  }, [load, latest])
  const retry = useCallback(() => {
    setResult(undefined)
    load()
  }, [load])
  const { data, error } = result?.query === query ? result : {}
  return { data, error, retry, last: result?.data }
}

/** 쪽을 나눈 문의 목록. 다음 쪽을 불러오는 동안은 이전 쪽을 보인다. */
function PagedList({ query, columns, gate }: { query: string; columns: Columns; gate: Gate }) {
  const [page, setPage] = useState(1)
  const { data: fresh, error, retry, last: previous } = useCases(gate, `${query}&page=${page}`)
  const data = error ? undefined : fresh ?? previous
  return (
    <section className="card" aria-busy={!fresh && !error}>
      <Title icon="chat" title="처리할 문의">{data && <p role="status">모두 {data.total_count.toLocaleString('ko-KR')}건</p>}</Title>
      {error ? <Failed message={error} retry={retry} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <>
          <Table name="목록" icon="chat" items={data.items} columns={columns} />
          <Pages page={page} last={Math.ceil(data.total_count / data.size)} onMove={setPage} />
        </>
      )}
    </section>
  )
}

function CaseList({ operator, sender, gate, receive, draining, round }: {
  operator: Operator; sender: Sender; gate: Gate; receive: Receive; draining: boolean; round: number
}) {
  const alive = useAlive()
  const [{ query, turn }, search] = useReducer(nextSearch, { query: 'box=OPEN', turn: 0 })
  const refresh = useCallback(() => search(null), [])
  const busy = useSending(sender, refresh) || draining
  const canReceive = operator.permissions.includes('CASE_WRITE')
  const [receiving, setReceiving] = useState(false)
  const [made, setMade] = useState<CaseItem | null>(null)
  const columns: Columns = {
    접수번호: (c) => <a href={`#cases/${c.case_id}`}>{c.case_no}</a>,
    중요도: (c) => <Badge code={c.priority} />,
    상태: (c) => <Badge code={c.status} />,
    종류: (c) => label(c.kind),
    분류: (c) => CATEGORIES[c.category] ?? c.category,
    내용: (c) => c.summary,
    접수자: (c) => label(c.reporter_type),
    담당자: (c) => (c.assignee_id === operator.operator_id ? '나' : (c.assignee_id ?? '없음')),
    접수: (c) => time(c.created_at),
  }
  return (
    <>
      <div className="head">
        <div>
          <h1>문의</h1>
          <p className="sub">접수된 문의를 찾고 담당자를 정해 처리합니다.</p>
        </div>
        {canReceive && receive !== 'blocked' && (
          <button className="soft" aria-expanded={receiving} onClick={() => setReceiving(!receiving)}><Icon name="headset" />{receiving ? '대리 접수 닫기' : '대리 접수'}</button>
        )}
      </div>
      {canReceive && receive === 'recover' && !busy && (
        <p role="alert" className="warn">
          이전 대리 접수가 저장됐는지 아직 몰라요. 목록에 없어도 나중에 저장될 수 있어요. 그때와 똑같은 내용으로 다시 접수하면 중복 없이 결과를 확인하고, 그 전에는 다른 문의를 접수할 수 없어요.
        </p>
      )}
      {canReceive && receive === 'blocked' && (
        <p role="alert" className="error">이전 대리 접수의 기록을 확인할 수 없어 중복을 막기 위해 이 탭에서는 접수할 수 없어요.</p>
      )}
      {made && <p role="status" className="ok">접수했습니다. <a href={`#cases/${made.case_id}`}>{made.case_no}</a></p>}
      {canReceive && receive !== 'blocked' && receiving && (
        // 이전 요청의 결과가 달라지면(round) 입력을 비워, 이미 저장된 내용을 새 문의로 다시 보내지 않게 한다
        <ReceiveForm key={round} sender={sender} gate={gate} busy={busy} recover={receive === 'recover'} onStart={() => setMade(null)} onDone={(item) => {
          if (!alive.current) return false
          // 접수번호를 화면에 바로 반영한 뒤에만 받았다고 알린다. 나중에 그리면 그 전에 온 조회 403이 결과를 지울 수 있다
          flushSync(() => setMade(item))
          refresh()
          return alive.current
        }} onDenied={() => {
          // 목록을 새로 만들어 이전 요약을 바로 지우고, 볼 권한이 남았는지 다시 조회한다
          if (alive.current) refresh()
        }} />
      )}
      <Filter onSearch={search}>
        <label>문의함<select name="box" defaultValue="OPEN">{BOXES.map(([code, name]) => <option key={code} value={code}>{name}</option>)}</select></label>
        <label>검색어<input name="keyword" maxLength={50} placeholder="접수번호, 회원·기사 번호, ID" /></label>
        <label>종류<select name="kind"><option value="">전체</option>{options(['INQUIRY', 'REPORT', 'LOST', 'FOUND'])}</select></label>
        <label>분류<select name="category"><option value="">전체</option>{categoryOptions(Object.keys(CATEGORIES))}</select></label>
        <label>중요도<select name="priority"><option value="">전체</option>{options(PRIORITIES)}</select></label>
        <label>담당자 ID<input name="assignee_id" maxLength={50} /></label>
        <Period />
      </Filter>
      <PagedList key={`${turn}/${round}`} query={query} columns={columns} gate={gate} />
    </>
  )
}

function ReceiveForm({ sender, gate, busy, recover, onStart, onDone, onDenied }: {
  sender: Sender; gate: Gate; busy: boolean; recover: boolean; onStart: () => void; onDone: (item: CaseItem) => boolean; onDenied: () => void
}) {
  const [error, setError] = useState('')

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (sender.isBusy()) return
    const form = event.currentTarget
    const values = Object.fromEntries([...new FormData(form)].map(([name, value]) => [name, String(value).trim()]))
    if (!values.reporter_id || !values.original) return setError('접수자 ID와 문의 내용을 입력해 주세요.')
    onStart()
    setError('')
    try {
      await gate.write<CaseItem>('/cases', { ...values, kind: 'INQUIRY' }, (item) => {
        if (!onDone(item)) return false
        form.reset()
        return true
      })
    } catch (e) {
      setError(messageOf(e))
      if (sender.wasDenied()) onDenied()
    }
  }

  return (
    <form className="card narrow decision" onSubmit={(event) => void submit(event)}>
      <h2><Icon name="headset" />대리 접수</h2>
      <fieldset disabled={busy}>
        <label>접수자<select name="reporter_type">{options(['CUSTOMER', 'DRIVER'])}</select></label>
        <label>접수자 ID<input name="reporter_id" maxLength={50} required autoComplete="off" /></label>
        <label>분류<select name="category">{categoryOptions(['CALL', 'FARE', 'ACCOUNT', 'APPLICATION'])}</select></label>
        <label>중요도<select name="priority">{options(PRIORITIES)}</select></label>
        <label>문의 내용<textarea name="original" maxLength={2000} rows={5} required /></label>
      </fieldset>
      {error && <p role="alert" className="error">{error}</p>}
      <button disabled={busy}>{busy ? '접수하고 있어요' : recover ? '이전 접수 재시도' : '접수'}</button>
    </form>
  )
}

function useCase(id: string, sender: Sender, gate: Gate) {
  const [state, setState] = useState<CaseScreen>({ loading: true, replies: [] })
  const drawn = useRef(state) // 마지막으로 화면에 실제로 그린 상태
  useLayoutEffect(() => { drawn.current = state })
  const [latest] = useState(createLatest)
  const load = useCallback(() => {
    // 조회에 실패하면 이전 내용도 지운다. 권한을 잃은 사람에게 원문을 계속 보이지 않는다
    void latest.run(() => gate.look(() => readCase(id), id), (result) => {
      setState((now) => nextLoaded(now, result))
    })
  }, [id, gate, latest])
  useLayoutEffect(() => {
    load()
    return latest.cancel
  }, [load, latest])
  const reload = useCallback(() => {
    const denied = sender.wasDenied()
    setState((now) => ({ ...nextLoading(now, denied), replies: denied ? [] : now.replies }))
    load()
  }, [load, sender])
  /** 접수 결과를 바로 그리고, 번호와 상태가 실제로 그려졌을 때만 true를 준다. 조회 실패나 첫 조회 중이면 그려지지 않는다. */
  const accepted = (made: Reply) => {
    flushSync(() => setState((now) => acceptReply(now, made)))
    return isReplyShown(drawn.current, made.reply_id)
  }
  const showReply = useCallback((next: ReplyStatus) => {
    setState((now) => ({ ...now, replies: updateReply(now.replies, next) }))
    if (next.status === 'SENT') reload()
  }, [reload])
  return { ...state, reload, accepted, showReply }
}

function CaseView({ id, operator, sender, gate, draining }: { id: string; operator: Operator; sender: Sender; gate: Gate; draining: boolean }) {
  const { data, error, loading, reload, replies, accepted, showReply } = useCase(id, sender, gate)
  const alive = useAlive()
  const busy = useSending(sender, reload) || draining
  const [notice, setNotice] = useState('')
  const [failure, setFailure] = useState('')

  const submit = async (job: () => Promise<unknown>, done: string) => {
    if (sender.isBusy()) return false
    setNotice('')
    setFailure('')
    try {
      const saved = await job()
      if (saved === undefined || !alive.current) return false
      setNotice(done)
      reload()
      return true
    } catch (e) {
      if (!alive.current) return false
      setFailure(messageOf(e))
      if (isStale(e)) reload()
      return false
    }
  }
  const send: Send = (action, body, done) =>
    submit(() => gate.write(`${casePath(id)}/${action}`, body, undefined, action === 'links' ? 'PATCH' : 'POST'), done)
  const sendReply = (body: string) => submit(async () => {
    let shown = false
    const saved = await gate.reply(id, body, (made) => {
      // 답변 번호와 상태가 화면에 그려진 뒤에만 받았다고 알린다. 화면이 닫혔거나 상세를 못 불러왔으면 복구 기록이 남아야 한다
      shown = alive.current && accepted(made) && alive.current
      return shown
    })
    if (!saved || shown || !alive.current) return saved
    reload()
    throw new ApiError(0, REPLY_UNSEEN)
  }, '답변을 접수했습니다. 실제 발송 여부는 아래에서 상태를 새로고침해 확인해 주세요.')

  return (
    <>
      <Back to="#cases">문의 목록으로</Back>
      <h1>문의 {data && <small>{data.detail.case_no}</small>}</h1>
      {notice && <p role="status" className="ok">{notice}</p>}
      {failure && <p role="alert" className="error">{failure}</p>}
      {error ? <Failed message={error} retry={reload} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <div className="columns" aria-busy={loading}>
          <div>
            <Summary data={data} operator={operator} />
            {replies.map((reply) => <ReplyCard key={reply.reply_id} reply={reply} loading={loading} gate={gate} onRead={showReply} />)}
            <History data={data} operator={operator} disabled={busy || loading} send={send} />
          </div>
          <div><Actions data={data} operator={operator} disabled={busy || loading} send={send} sendReply={sendReply} /></div>
        </div>
      )}
    </>
  )
}

function Summary({ data: { detail }, operator }: { data: LoadedCase; operator: Operator }) {
  return (
    <>
      <section className="card narrow">
        <h2><Icon name="chat" />{label(detail.kind)} <Badge code={detail.status} /></h2>
        <div className="quote"><span>문의 내용</span><pre>{detail.original}</pre></div>
        <Facts items={{
          분류: CATEGORIES[detail.category] ?? detail.category,
          중요도: <Badge code={detail.priority} />,
          접수자: `${label(detail.reporter_type)} · ${detail.reporter_id}`,
          '접수 시각': time(detail.created_at),
          담당자: detail.assignee_id === operator.operator_id ? '나' : (detail.assignee_id ?? '없음'),
          ...(detail.reported_plate_number && { '신고한 차량번호': detail.reported_plate_number }),
          ...Object.fromEntries(detail.links.map((link) => [`연결된 ${LINKS[link.type] ?? link.type} (${link.link_id.slice(-6)})`, link.target_id])),
        }} />
      </section>
      {detail.replies.length > 0 && (
        <section className="card narrow">
          <h2><Icon name="share" />보낸 답변</h2>
          <ul className="replies">{detail.replies.map((reply) => <li key={reply.reply_id}><pre>{reply.body}</pre><span className="sub">답변 번호 {reply.reply_id} · {REPLIES.SENT} · {time(reply.sent_at)}</span></li>)}</ul>
        </section>
      )}
      {detail.resolution && (
        <section className="card narrow">
          <h2><Icon name="check" />{detail.status === 'RESOLVED' ? '처리 결과' : '이전 처리 결과'}</h2>
          <Facts items={{ 근거: detail.resolution.evidence, 결과: detail.resolution.result, '완료 시각': time(detail.resolution.resolved_at) }} />
        </section>
      )}
    </>
  )
}

/** 복원한 답변은 처음 한 번 현재 상태를 확인한다. 새 상세 조회가 시작되면 이전 카드의 응답을 버린다. */
function ReplyCard({ reply, loading, gate, onRead }: { reply: ReplyCardData; loading: boolean; gate: Gate; onRead: (next: ReplyStatus) => void }) {
  const [latest] = useState(createLatest)
  const [initial] = useState(reply)
  const [lookup, setLookup] = useState({ item: reply, reading: reply.body === undefined, error: '' })
  const { reading, error } = lookup.item === reply ? lookup : { reading: false, error: '' }
  useLayoutEffect(() => latest.cancel, [latest, loading, reply])

  const check = useCallback((item: ReplyCardData) => {
    void latest.run(() => gate.look(() => readReply(item.case_id, item.reply_id), item.case_id), (result) => {
      setLookup({ item, reading: false, error: result.error ?? '' })
      if (result.data) onRead(result.data)
    })
  }, [latest, gate, onRead])
  useEffect(() => {
    if (initial.body === undefined) check(initial)
  }, [initial, check])

  function refresh() {
    setLookup({ item: reply, reading: true, error: '' })
    check(reply)
  }

  return (
    <section className="card narrow">
      <h2><Icon name="share" />접수한 답변</h2>
      <p className="sub">답변 번호 {reply.reply_id}</p>
      {reply.body !== undefined && <div className="quote"><pre>{reply.body}</pre></div>}
      <div role="status"><Facts items={{ 상태: REPLIES[reply.status], '보낸 시각': time(reply.sent_at) }} /></div>
      {error && <p role="alert" className="error">{error}</p>}
      {reply.status !== 'SENT' && <button className="soft" disabled={reading || loading} onClick={refresh}>{reading ? '확인하고 있어요' : '상태 새로고침'}</button>}
    </section>
  )
}

function Actions({ data: { detail }, operator, disabled, send, sendReply }: {
  data: LoadedCase; operator: Operator; disabled: boolean; send: Send; sendReply: (body: string) => Promise<boolean>
}) {
  const can = actionsFor(detail, operator)
  const { version } = detail
  const me = operator.operator_id
  const assignee: Field = { name: 'assignee_id', title: '새 담당자 ID', max: 50 }
  return (
    <>
      {can.assign && (
        <>
          <ActionForm title="내가 맡기" fields={[REASON]} button="맡기" disabled={disabled}
            onSend={(values) => send('assignments', { ...values, assignee_id: me, version }, '담당자로 지정했습니다.')} />
          <ActionForm title="담당자 지정" fields={[assignee, REASON]} button="지정" disabled={disabled}
            onSend={(values) => send('assignments', { ...values, version }, '담당자를 지정했습니다.')} />
        </>
      )}
      {can.takeOver && (
        <ActionForm title="인수" hint="담당자가 계정 중지나 권한 변경으로 처리할 수 없을 때만 넘겨받을 수 있어요." fields={[REASON]} button="넘겨받기" disabled={disabled}
          onSend={(values) => send('assignments', { ...values, assignee_id: me, version }, '문의를 넘겨받았습니다.')} />
      )}
      {can.reply && (
        <ActionForm title="답변" hint="접수자에게 보낼 내용이에요. 접수 결과를 확인하지 못했다면 그때와 똑같은 내용으로 다시 접수해 주세요. 중복으로 접수되지 않고, 그 전에는 다른 답변을 접수할 수 없어요."
          fields={[REPLY]} button="답변 접수" disabled={disabled} onSend={(values) => sendReply(values.body)} />
      )}
      {can.note && (
        <ActionForm title="메모" hint="운영자만 볼 수 있어요." fields={[NOTE]} button="메모 저장" disabled={disabled}
          onSend={(values) => send('notes', values, '메모를 저장했습니다.')} />
      )}
      {detail.reporter_type === 'CUSTOMER' && detail.assignee_id === me && operator.permissions.includes('CASE_WRITE') && (
        <LinkForm key={version} version={version} disabled={disabled} send={send} />
      )}
      {can.resolve && (
        <ActionForm title="완료" fields={[{ name: 'evidence', title: '처리 근거', max: 2000, rows: 3 }, { name: 'result', title: '처리 결과', max: 2000, rows: 3 }]}
          button="완료 처리" disabled={disabled} onSend={(values) => send('resolution', { ...values, version }, '문의를 완료했습니다.')} />
      )}
      {can.transfer && (
        <ActionForm title="이관" hint="이관하면 이 문의에 메모를 남기거나 완료할 수 없어요." fields={[assignee, REASON]} button="이관" disabled={disabled}
          onSend={(values) => send('assignments', { ...values, version }, '문의를 이관했습니다.')} />
      )}
      {can.reopen && (
        <ActionForm title="재개" hint="이전 처리 결과는 그대로 남아요." fields={[REASON]} button="재개" disabled={disabled}
          onSend={(values) => send('reopen', { ...values, version }, '문의를 재개했습니다.')} />
      )}
    </>
  )
}

function LinkField({ field, title, disabled }: { field: 'call_id' | 'trip_id'; title: string; disabled: boolean }) {
  const [mode, setMode] = useState('keep')
  const modeId = useId()
  return (
    <>
      <label htmlFor={modeId}>{title} 연결</label>
      <select id={modeId} name={`${field}_mode`} value={mode} disabled={disabled} onChange={(event) => setMode(event.target.value)}>
        <option value="keep">유지</option>
        <option value="set">연결 또는 변경</option>
        <option value="clear">연결 해제</option>
      </select>
      {mode === 'set' && <label>{title} ID<input name={field} maxLength={50} required disabled={disabled} /></label>}
    </>
  )
}

function LinkForm({ version, disabled, send }: { version: number; disabled: boolean; send: Send }) {
  const [empty, setEmpty] = useState(false)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const changes: Record<string, string | null> = {}
    for (const name of ['call_id', 'trip_id']) {
      const mode = fields.get(`${name}_mode`)
      if (mode === 'clear') changes[name] = null
      if (mode === 'set') changes[name] = String(fields.get(name) ?? '').trim()
    }
    const reason = String(fields.get('reason') ?? '').trim()
    const missing = !reason || Object.keys(changes).length === 0 || Object.values(changes).includes('')
    setEmpty(missing)
    if (missing) return
    await send('links', { ...changes, reason, version }, '관련 기록을 저장했습니다.')
  }

  return (
    <form className="card narrow decision" onSubmit={submit}>
      <h2><Icon name="receipt" />관련 기록 연결</h2>
      <LinkField field="call_id" title="호출" disabled={disabled} />
      <LinkField field="trip_id" title="운행" disabled={disabled} />
      <label>연결 변경 사유<input name="reason" maxLength={500} required disabled={disabled} /></label>
      {empty && <p role="alert" className="error">변경할 기록과 사유를 입력해 주세요.</p>}
      <button disabled={disabled}>관련 기록 저장</button>
    </form>
  )
}

function History({ data: { detail, events }, operator, disabled, send }: { data: LoadedCase; operator: Operator; disabled: boolean; send: Send }) {
  const [chosen, setChosen] = useState<string | null>(null)
  const canCorrect = actionsFor(detail, operator).note
  const target = canCorrect ? events.find((event) => event.entry_id === chosen) : undefined
  const numberOf = (entryId: string) => events.findIndex((event) => event.entry_id === entryId) + 1

  async function correct(event: CaseEvent, values: Record<string, string>) {
    const saved = await send(`notes/${encodeURIComponent(event.entry_id)}/corrections`, values, '메모를 정정했습니다.')
    if (saved) setChosen(null)
    return saved
  }

  return (
    <section className="card">
      <h2><Icon name="history" />처리 이력</h2>
      {events.length === 0 ? <p className="sub">아직 처리 이력이 없어요.</p> : (
        <Timeline items={events.map((event, i) => ({
          at: time(event.occurred_at),
          title: `${i + 1}번 ${EVENTS[event.type] ?? event.type}${event.previous_entry_id ? ` (${numberOf(event.previous_entry_id)}번)` : ''}`,
          sub: (
            <>
              <pre>{event.note ?? '-'}</pre>
              운영자 {event.operator_id === operator.operator_id ? '나' : event.operator_id}
              {canCorrect && event.type === 'NOTE' && <> · <button className="link" disabled={disabled} onClick={() => setChosen(event.entry_id)}>정정</button></>}
            </>
          ),
          look: event.type === 'NOTE' ? 'plain' : 'primary',
        }))} />
      )}
      {target && (
        <ActionForm key={target.entry_id} title={`${numberOf(target.entry_id)}번 메모 정정`} hint="원래 메모는 지워지지 않고 함께 남아요."
          fields={[{ ...NOTE, title: '고친 메모' }, REASON]} button="정정 저장" disabled={disabled}
          onSend={(values) => correct(target, values)} onCancel={() => setChosen(null)} />
      )}
    </section>
  )
}

function ActionForm({ title, hint, fields, button, disabled, onSend, onCancel }: {
  title: string; hint?: string; fields: Field[]; button: string; disabled: boolean
  onSend: (values: Record<string, string>) => Promise<boolean>; onCancel?: () => void
}) {
  const [missing, setMissing] = useState(false)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const entered = new FormData(form)
    const values = Object.fromEntries(fields.map(({ name }) => [name, String(entered.get(name) ?? '').trim()]))
    const empty = Object.values(values).includes('')
    setMissing(empty)
    if (!empty && (await onSend(values))) form.reset()
  }

  return (
    <form className="card narrow decision" onSubmit={(event) => void submit(event)}>
      <h2><Icon name={ACTION_ICONS[title] ?? 'chat'} />{title}</h2>
      {hint && <p className="sub">{hint}</p>}
      <fieldset disabled={disabled}>
        {fields.map(({ name, title: text, max, rows }) => (
          <label key={name}>{text}{rows ? <textarea name={name} maxLength={max} rows={rows} required /> : <input name={name} maxLength={max} required autoComplete="off" />}</label>
        ))}
      </fieldset>
      {missing && <p role="alert" className="error">빈칸 없이 입력해 주세요.</p>}
      <button disabled={disabled}>{button}</button>
      {onCancel && <button type="button" className="soft" onClick={onCancel}>닫기</button>}
    </form>
  )
}
