import { useCallback, useEffect, useLayoutEffect, useReducer, useRef, useState, useSyncExternalStore, type FormEvent } from 'react'
import { accessOf, actionsFor, casePath, createLatest, createSender, isStale, messageOf, nextLoading, nextSearch, readCase, type CaseEvent, type CaseItem, type LoadedCase, type Sender } from '../api/cases.ts'
import type { Operator } from '../api/client.ts'
import { Facts, Failed, Filter, List, Period } from '../components.tsx'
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
const PRIORITIES = ['NORMAL', 'HIGH', 'URGENT']
const REASON: Field = { name: 'reason', title: '사유', max: 500, rows: 2 }
const NOTE: Field = { name: 'note', title: '메모', max: 2000, rows: 4 }

const options = (codes: string[]) => codes.map((code) => <option key={code} value={code}>{label(code)}</option>)
const categoryOptions = (codes: string[]) => codes.map((code) => <option key={code} value={code}>{CATEGORIES[code]}</option>)

export default function Cases({ id, operator }: { id?: string; operator: Operator }) {
  if (!operator.permissions.includes('CASE_READ')) return <p role="alert" className="error">문의를 볼 권한이 없습니다.</p>
  // 로그인이나 권한이 바뀌면 같은 주소라도 화면을 새로 만들어, 이전 사람의 내용·입력·재시도 키를 버리고 다시 조회한다
  return <Screens key={accessOf(operator)} id={id} operator={operator} />
}

/** 목록과 상세를 오가도 재시도 키를 함께 쓴다. 화면 상태는 문의마다 새로 만든다. */
function Screens({ id, operator }: { id?: string; operator: Operator }) {
  const [sender] = useState(createSender)
  return id ? <CaseView key={id} id={id} operator={operator} sender={sender} /> : <CaseList operator={operator} sender={sender} />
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

function CaseList({ operator, sender }: { operator: Operator; sender: Sender }) {
  const alive = useAlive()
  const [{ query, turn }, search] = useReducer(nextSearch, { query: 'box=OPEN', turn: 0 })
  const refresh = useCallback(() => search(null), [])
  const busy = useSending(sender, refresh)
  const [receiving, setReceiving] = useState(false)
  const [made, setMade] = useState<CaseItem | null>(null)
  return (
    <>
      <h1>문의</h1>
      <p className="sub">접수된 문의를 찾고 담당자를 정해 처리합니다.</p>
      {operator.permissions.includes('CASE_WRITE') && (
        <button className="soft" aria-expanded={receiving} onClick={() => setReceiving(!receiving)}>{receiving ? '대리 접수 닫기' : '대리 접수'}</button>
      )}
      {made && <p role="status" className="ok">접수했습니다. <a href={`#cases/${made.case_id}`}>{made.case_no}</a></p>}
      {receiving && (
        <ReceiveForm sender={sender} busy={busy} onStart={() => setMade(null)} onDone={(item) => {
          if (!alive.current) return
          setMade(item)
          refresh()
        }} onDenied={() => {
          // 목록을 새로 만들어 이전 요약을 바로 지우고, 볼 권한이 남았는지 다시 조회한다
          if (alive.current) refresh()
        }} />
      )}
      <section className="card">
        <Filter onSearch={search}>
          <label>문의함<select name="box" defaultValue="OPEN">{BOXES.map(([code, name]) => <option key={code} value={code}>{name}</option>)}</select></label>
          <label>검색어<input name="keyword" maxLength={50} placeholder="접수번호, 회원·기사 번호, ID" /></label>
          <label>종류<select name="kind"><option value="">전체</option>{options(['INQUIRY', 'REPORT', 'LOST', 'FOUND'])}</select></label>
          <label>분류<select name="category"><option value="">전체</option>{categoryOptions(Object.keys(CATEGORIES))}</select></label>
          <label>중요도<select name="priority"><option value="">전체</option>{options(PRIORITIES)}</select></label>
          <label>담당자 ID<input name="assignee_id" maxLength={50} /></label>
          <Period />
        </Filter>
        <List<CaseItem>
          key={turn}
          path="/cases"
          query={query}
          columns={{
            접수번호: (c) => <a href={`#cases/${c.case_id}`}>{c.case_no}</a>,
            중요도: (c) => label(c.priority),
            상태: (c) => label(c.status),
            종류: (c) => label(c.kind),
            분류: (c) => CATEGORIES[c.category] ?? c.category,
            내용: (c) => c.summary,
            접수자: (c) => label(c.reporter_type),
            담당자: (c) => (c.assignee_id === operator.operator_id ? '나' : (c.assignee_id ?? '없음')),
            접수: (c) => time(c.created_at),
          }}
        />
      </section>
    </>
  )
}

function ReceiveForm({ sender, busy, onStart, onDone, onDenied }: {
  sender: Sender; busy: boolean; onStart: () => void; onDone: (item: CaseItem) => void; onDenied: () => void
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
      const item = await sender.send<CaseItem>('/cases', { ...values, kind: 'INQUIRY' })
      if (!item) return
      form.reset()
      onDone(item)
    } catch (e) {
      setError(messageOf(e))
      if (sender.wasDenied()) onDenied()
    }
  }

  return (
    <form className="card narrow decision" onSubmit={(event) => void submit(event)}>
      <h2>대리 접수</h2>
      <fieldset disabled={busy}>
        <label>접수자<select name="reporter_type">{options(['CUSTOMER', 'DRIVER'])}</select></label>
        <label>접수자 ID<input name="reporter_id" maxLength={50} required autoComplete="off" /></label>
        <label>분류<select name="category">{categoryOptions(['CALL', 'FARE', 'ACCOUNT', 'APPLICATION'])}</select></label>
        <label>중요도<select name="priority">{options(PRIORITIES)}</select></label>
        <label>문의 내용<textarea name="original" maxLength={2000} rows={5} required /></label>
      </fieldset>
      {error && <p role="alert" className="error">{error}</p>}
      <button disabled={busy}>{busy ? '접수하고 있어요' : '접수'}</button>
    </form>
  )
}

type Loading = { data?: LoadedCase; error?: string; loading: boolean }

function useCase(id: string, sender: Sender) {
  const [state, setState] = useState<Loading>({ loading: true })
  const [latest] = useState(createLatest)
  const load = useCallback(() => {
    // 조회에 실패하면 이전 내용도 지운다. 권한을 잃은 사람에게 원문을 계속 보이지 않는다
    void latest.run(() => readCase(id), (result) => setState({ ...result, loading: false }))
  }, [id, latest])
  useEffect(() => {
    load()
    return latest.cancel
  }, [load, latest])
  const reload = useCallback(() => {
    const denied = sender.wasDenied()
    setState((now) => nextLoading(now, denied))
    load()
  }, [load, sender])
  return { ...state, reload }
}

function CaseView({ id, operator, sender }: { id: string; operator: Operator; sender: Sender }) {
  const { data, error, loading, reload } = useCase(id, sender)
  const alive = useAlive()
  const busy = useSending(sender, reload)
  const [notice, setNotice] = useState('')
  const [failure, setFailure] = useState('')

  const send: Send = async (action, body, done) => {
    if (sender.isBusy()) return false
    setNotice('')
    setFailure('')
    try {
      const saved = await sender.send(`${casePath(id)}/${action}`, body)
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

  return (
    <>
      <a href="#cases">문의 목록으로</a>
      <h1>문의 {data && <small>{data.detail.case_no}</small>}</h1>
      {notice && <p role="status" className="ok">{notice}</p>}
      {failure && <p role="alert" className="error">{failure}</p>}
      {error ? <Failed message={error} retry={reload} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <div aria-busy={loading}>
          <Summary data={data} operator={operator} />
          <Actions data={data} operator={operator} disabled={busy || loading} send={send} />
          <History data={data} operator={operator} disabled={busy || loading} send={send} />
        </div>
      )}
    </>
  )
}

function Summary({ data: { detail }, operator }: { data: LoadedCase; operator: Operator }) {
  return (
    <>
      <section className="card narrow">
        <h2>{label(detail.kind)} · {label(detail.status)}</h2>
        <Facts items={{
          분류: CATEGORIES[detail.category] ?? detail.category,
          중요도: label(detail.priority),
          접수자: `${label(detail.reporter_type)} · ${detail.reporter_id}`,
          '접수 시각': time(detail.created_at),
          담당자: detail.assignee_id === operator.operator_id ? '나' : (detail.assignee_id ?? '없음'),
          ...(detail.reported_plate_number && { '신고한 차량번호': detail.reported_plate_number }),
          ...Object.fromEntries(detail.links.map((link) => [`연결된 ${LINKS[link.type] ?? link.type} (${link.link_id.slice(-6)})`, link.target_id])),
        }} />
      </section>
      <section className="card narrow">
        <h2>문의 내용</h2>
        <pre>{detail.original}</pre>
      </section>
      {detail.replies.length > 0 && (
        <section className="card narrow">
          <h2>보낸 답변</h2>
          <ul>{detail.replies.map((reply) => <li key={reply.reply_id}><pre>{reply.body}</pre><span className="sub">{time(reply.sent_at)}</span></li>)}</ul>
        </section>
      )}
      {detail.resolution && (
        <section className="card narrow">
          <h2>{detail.status === 'RESOLVED' ? '처리 결과' : '이전 처리 결과'}</h2>
          <Facts items={{ 근거: detail.resolution.evidence, 결과: detail.resolution.result, '완료 시각': time(detail.resolution.resolved_at) }} />
        </section>
      )}
    </>
  )
}

function Actions({ data: { detail }, operator, disabled, send }: { data: LoadedCase; operator: Operator; disabled: boolean; send: Send }) {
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
      {can.note && (
        <ActionForm title="메모" hint="운영자만 볼 수 있어요." fields={[NOTE]} button="메모 저장" disabled={disabled}
          onSend={(values) => send('notes', values, '메모를 저장했습니다.')} />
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
      <h2>처리 이력</h2>
      {events.length === 0 ? <p className="sub">아직 처리 이력이 없어요.</p> : (
        <div className="scroll" tabIndex={0} role="region" aria-label="처리 이력">
          <table>
            <thead><tr>{['번호', '시각', '종류', '운영자', '내용', '정정'].map((name) => <th key={name} scope="col">{name}</th>)}</tr></thead>
            <tbody>
              {events.map((event, i) => (
                <tr key={event.entry_id}>
                  <td>{i + 1}</td>
                  <td>{time(event.occurred_at)}</td>
                  <td>{EVENTS[event.type] ?? event.type}{event.previous_entry_id && ` (${numberOf(event.previous_entry_id)}번)`}</td>
                  <td>{event.operator_id === operator.operator_id ? '나' : event.operator_id}</td>
                  <td><pre>{event.note ?? '-'}</pre></td>
                  <td>{canCorrect && event.type === 'NOTE' ? <button className="link" disabled={disabled} onClick={() => setChosen(event.entry_id)}>정정</button> : '-'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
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
      <h2>{title}</h2>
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
