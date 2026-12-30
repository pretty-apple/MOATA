import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type FormEvent } from 'react'
import { createLatest } from '../api/cases.ts'
import type { Operator } from '../api/client.ts'
import {
  actionsFor, createGuard, createLinkKeys, endNotice, findTripId, handoverOf, isPaired, koreaNow, linkNotice, partnerOf, readTripItems, selectionOf,
  type Guard, type Link, type LostItem, type Notice, type Selection, type Sent,
} from '../api/lost-items.ts'
import { Back, Badge, Choice, Facts, Failed, Filter, Icon, List } from '../components.tsx'
import { label, lostItem, time } from '../labels.ts'

const SIDES = [
  { kind: 'LOST', title: '분실 신고', at: '잃어버린 시각' },
  { kind: 'FOUND', title: '습득 신고', at: '발견한 시각' },
] as const
const CaseLink = ({ item, text = item.case_no }: { item: LostItem; text?: string }) => <a href={`#cases/${item.case_id}`}>{text}</a>

type Search = { turn: number; query?: string; trip?: string; error?: string; missing?: boolean }

export function LostItems({ operator }: { operator: Operator }) {
  const [search, setSearch] = useState<Search>({ turn: 0, query: '' })
  const [latest] = useState(createLatest)
  useEffect(() => latest.cancel, [latest])
  const canReadTrip = operator.permissions.includes('TRIP_READ')

  function find(text: string) {
    const params = new URLSearchParams(text)
    const trip = params.get('trip')
    params.delete('trip')
    latest.cancel()
    if (!trip) return setSearch(({ turn }) => ({ turn: turn + 1, query: params.toString() }))
    setSearch(({ turn }) => ({ turn: turn + 1, trip: text }))
    void latest.run(() => findTripId(trip), ({ data, error }) => {
      if (data) params.set('trip_id', data)
      setSearch(({ turn }) => (error !== undefined ? { turn, trip: text, error } : data ? { turn, query: params.toString() } : { turn, missing: true }))
    })
  }

  return (
    <>
      <h1>분실물</h1>
      <p className="sub">분실 신고와 습득 신고를 찾고, 같은 운행의 신고를 대조해 연결합니다.</p>
      <Filter onSearch={find}>
        <label>운행<input name="trip" maxLength={50} placeholder="T-2391, 운행 ID" /></label>
        <label>물품<input name="keyword" maxLength={100} placeholder="이름, 특징, L-074, F-027" /></label>
        <Choice name="kind" title="종류" codes={['LOST', 'FOUND']} />
        <label>상태<select name="status"><option value="">전체</option>{['UNMATCHED', 'MATCHED', 'HANDED_OVER'].map((code) => <option key={code} value={code}>{lostItem(code)}</option>)}</select></label>
      </Filter>
      {search.missing && <p role="status">운행을 찾지 못했습니다.</p>}
      {search.error && <Failed message={search.error} retry={() => find(search.trip!)} />}
      {search.trip && !search.error && <p aria-busy="true">운행을 찾고 있어요</p>}
      {search.query !== undefined && (
        <section className="card">
          <List<LostItem>
            key={search.turn}
            path="/lost-items"
            title="분실물 목록"
            icon="lost"
            query={search.query}
            columns={{
              접수번호: (i) => <CaseLink item={i} />,
              종류: (i) => label(i.kind),
              물품: (i) => i.item_name || '-',
              특징: (i) => i.features || '-',
              위치: (i) => i.location || '-',
              '잃어버리거나 발견한 시각': (i) => time(i.occurred_at),
              상태: (i) => <Badge code={i.status} text={lostItem(i.status)} />,
              운행: (i) => (i.trip_id === null ? '-' : canReadTrip ? <a href={`#trips/${i.trip_id}`}>{i.trip_id}</a> : i.trip_id),
              대조: (i) => (i.trip_id ? <a href={`#lost-items/${i.trip_id}`} aria-label={`${i.case_no} 대조하기`}>대조하기</a> : '운행 정보 없음'),
            }}
          />
        </section>
      )}
    </>
  )
}

export function LostItemMatch({ tripId }: { tripId: string }) {
  const [guard] = useState(createGuard)
  const { operator, error } = useSyncExternalStore(guard.subscribe, guard.read)
  useEffect(() => {
    void guard.enter()
    return guard.leave
  }, [guard])
  return (
    <>
      <Back to="#lost-items">분실물 목록으로</Back>
      <h1>분실물 대조 <small>{tripId}</small></h1>
      {error ? <Failed message={error} retry={() => void guard.enter()} /> : !operator ? <p aria-busy="true">로그인과 권한을 확인하고 있어요</p>
        : <Match tripId={tripId} guard={guard} operator={operator} />}
    </>
  )
}

const keys = createLinkKeys()

type Shown = { ids: Selection; notice: Notice; remake: (items: LostItem[] | undefined) => Notice; body: unknown }

function Match({ tripId, guard, operator }: { tripId: string; guard: Guard; operator: Operator }) {
  const [loaded, setLoaded] = useState<{ items?: LostItem[]; error?: string }>({})
  const [picked, setPicked] = useState<Selection>({})
  const [shown, setShown] = useState<Shown | null>(null)
  const [busy, setBusy] = useState(false)
  const [latest] = useState(createLatest)
  const message = useRef<HTMLDivElement>(null)

  const read = useCallback(async () => {
    let items: LostItem[] | undefined
    await latest.run(() => guard.look(() => readTripItems(tripId)), ({ data, error }) => {
      items = data
      if (data) keys.observe(data)
      if (data || error !== undefined) setLoaded({ items: data, error })
    })
    return items
  }, [guard, latest, tripId])
  useEffect(() => {
    void read()
    return latest.cancel
  }, [read, latest])
  useEffect(() => {
    if (shown) message.current?.focus()
  }, [shown])

  const { items, error } = loaded
  const [lost, found] = SIDES.map(({ kind }) => items?.find((item) => item.item_id === picked[kind]))
  const can = actionsFor(lost, found, operator)
  const lonely = [lost, found].filter((item) => item && items && isPaired(item) && !partnerOf(items, item))
  const apart = lost && found && lonely.length === 0 && (isPaired(lost) || isPaired(found)) && !partnerOf([found], lost)
  const visible = shown && shown.ids.LOST === picked.LOST && shown.ids.FOUND === picked.FOUND ? shown : null

  async function pick(item: LostItem) {
    if (busy || !items) return
    const next = selectionOf(items, item, picked)
    setPicked(next)
    if (!isPaired(item) || partnerOf(items, item)) return
    setBusy(true)
    const fresh = await read()
    const again = fresh?.find((one) => one.item_id === item.item_id)
    if (fresh && again) setPicked(selectionOf(fresh, again, next))
    setBusy(false)
  }

  async function reread() {
    setBusy(true)
    const fresh = await read()
    setShown((now) => now && { ...now, notice: now.remake(fresh) })
    setBusy(false)
  }

  async function send(path: string, body: unknown, make: (sent: Sent, fresh: LostItem[] | undefined) => Notice, linking?: Link) {
    if (busy) return
    setBusy(true)
    setShown(null)
    const me = operator.operator_id
    const sent = await guard.post(path, body, linking && (() => keys.keyFor(me, linking)))
    if (linking) keys.ended(me, linking, sent.kind)
    if (sent.kind === 'gone') return
    if (sent.kind === 'refused' && sent.status === 403) await guard.check().catch(() => undefined)
    const fresh = sent.kind === 'blocked' ? items : await read()
    setShown({ ids: picked, notice: make(sent, fresh), remake: (next) => make(sent, next), body })
    setBusy(false)
  }

  function link(body: Link, ids: [string, string], isRetry = false) {
    void send('/lost-item-pairs', body, (sent, fresh) => {
      const notice = linkNotice(sent, ids, fresh)
      return isRetry && sent.kind === 'blocked' ? { ...notice, again: 'link' } : notice
    }, body)
  }

  function finish(action: 'unlink' | 'handover', body: unknown) {
    if (!lost?.pair_id || !found) return
    const pairId = lost.pair_id
    const ids: [string, string] = [lost.item_id, found.item_id]
    void send(`/lost-item-pairs/${encodeURIComponent(pairId)}/${action}`, body, (sent, fresh) => endNotice(action, sent, pairId, ids, fresh))
  }

  function checkAgain() {
    if (visible?.notice.again === 'link') link(visible.body as Link, [picked.LOST!, picked.FOUND!], true)
    else void reread()
  }

  return (
    <>
      {visible && (
        <div ref={message} tabIndex={-1}>
          <p role={visible.notice.tone === 'error' ? 'alert' : 'status'} className={visible.notice.tone}>{visible.notice.text}</p>
          {visible.notice.again && <button className="soft" disabled={busy} onClick={checkAgain}>다시 확인</button>}
        </div>
      )}
      {error !== undefined ? <Failed message={error} retry={() => { setLoaded({}); void reread() }} /> : !items ? <p aria-busy="true">불러오고 있어요</p> : (
        <div aria-busy={busy}>
          {busy && <p role="status" className="sub">처리하고 있어요</p>}
          <div className="columns">
            {SIDES.map((side) => (
              <Side key={side.kind} {...side} items={items.filter((item) => item.kind === side.kind)} chosen={side.kind === 'LOST' ? lost : found} disabled={busy} onPick={(item) => void pick(item)} />
            ))}
          </div>
          {!busy && lonely.length > 0 && <p role="alert" className="error">연결된 상대를 확인하지 못했습니다.</p>}
          {!busy && apart && (
            <div className="warn">
              <p role="status">고른 두 신고가 서로 연결된 상태가 아닙니다.</p>
              {[lost, found].filter(isPaired).map((item) => <button key={item.item_id} className="soft" onClick={() => void pick(item)}>{item.case_no}의 연결된 상대 보기</button>)}
            </div>
          )}
          {lost && found && can.link && (
            <ReasonForm
              key={`${lost.item_id}/${found.item_id}`} title="연결" hint="두 신고가 같은 물건이라고 판단한 근거를 적어 주세요." button="연결하기" disabled={busy}
              onSend={(reason) => link({ lost_case_id: lost.case_id, found_case_id: found.case_id, reason }, [lost.item_id, found.item_id])}
            />
          )}
          {lost && found && can.end && (
            <div className="columns" key={lost.pair_id}>
              <HandoverForm lost={lost} found={found} disabled={busy} onSend={(body) => finish('handover', body)} />
              <ReasonForm title="연결 해제" hint="잘못 연결한 경우 사유를 남기고 해제하세요." button="연결 해제" disabled={busy} onSend={(reason) => finish('unlink', { reason })} />
            </div>
          )}
          {lost && found && lonely.length === 0 && !apart && lost.status === 'HANDED_OVER' && (
            <section className="card">
              <h2><Icon name="check" />인계 완료</h2>
              <p>돌려준 물품이라 조회만 할 수 있습니다. 인계 방법은 문의의 처리 이력에서 확인하세요.</p>
              <p><CaseLink item={lost} text={`${lost.case_no} 처리 이력`} /> · <CaseLink item={found} text={`${found.case_no} 처리 이력`} /></p>
            </section>
          )}
        </div>
      )}
    </>
  )
}

function Side({ kind, title, at, items, chosen, disabled, onPick }: {
  kind: string; title: string; at: string; items: LostItem[]; chosen: LostItem | undefined; disabled: boolean; onPick: (item: LostItem) => void
}) {
  return (
    <section className="card">
      <h2><Icon name="lost" />{title}{chosen && <Badge code={chosen.status} text={lostItem(chosen.status)} />}</h2>
      {items.length === 0 ? <p>이 운행에 접수된 {title}가 없습니다.</p> : (
        <fieldset disabled={disabled}>
          <legend>대조할 신고를 하나 고르세요.</legend>
          {items.map((item) => (
            <label key={item.item_id} className="check">
              <input type="radio" name={kind} checked={item === chosen} onChange={() => onPick(item)} />
              <span>{item.case_no} · {item.item_name} · {lostItem(item.status)}</span>
            </label>
          ))}
        </fieldset>
      )}
      {chosen && <div className="quote"><span>{chosen.case_no} · 물품과 특징</span><strong>{chosen.item_name || '-'}</strong><p>{chosen.features || '-'}</p></div>}
      {chosen && (
        <Facts items={{
          위치: chosen.location || null, [at]: time(chosen.occurred_at),
          '접수한 사람과 시각': <CaseLink item={chosen} text={`${chosen.case_no} 문의에서 보기`} />,
        }} />
      )}
    </section>
  )
}

function ReasonForm({ title, hint, button, disabled, onSend }: { title: string; hint: string; button: string; disabled: boolean; onSend: (reason: string) => void }) {
  const [reason, setReason] = useState('')
  function submit(event: FormEvent) {
    event.preventDefault()
    if (reason.trim()) onSend(reason.trim())
  }
  return (
    <form className="card decision" onSubmit={submit}>
      <h2><Icon name="swap" />{title}</h2>
      <p className="sub">{hint}</p>
      <label>사유<textarea rows={2} maxLength={500} required disabled={disabled} value={reason} onChange={(e) => setReason(e.target.value)} /></label>
      <button disabled={disabled || !reason.trim()}>{button}</button>
    </form>
  )
}

function HandoverForm({ lost, found, disabled, onSend }: { lost: LostItem; found: LostItem; disabled: boolean; onSend: (body: unknown) => void }) {
  const [form, setForm] = useState(() => ({ checked: false, method: '', at: koreaNow(Date.now()) }))
  const [isReviewing, setIsReviewing] = useState(false)
  const [problem, setProblem] = useState('')

  function submit(event: FormEvent) {
    event.preventDefault()
    const { body, problem: wrong = '' } = handoverOf(form, Date.now())
    setProblem(wrong)
    setIsReviewing(!!body && !isReviewing)
    if (body && isReviewing) onSend(body)
  }

  return (
    <form className="card decision" onSubmit={submit}>
      <h2><Icon name="receipt" />인계 완료</h2>
      {isReviewing ? (
        <>
          <Facts items={{
            물품: `${lost.case_no} ${lost.item_name} / ${found.case_no} ${found.item_name}`, '본인 확인': '확인함', '인계 방법과 장소': form.method.trim(), '인계 시각': time(`${form.at}+09:00`),
          }} />
          <p className="warn">인계 완료로 기록하면 되돌릴 수 없습니다.</p>
          <button className="danger" disabled={disabled}>인계 완료로 기록</button>
          <button type="button" className="soft" disabled={disabled} onClick={() => setIsReviewing(false)}>고치기</button>
        </>
      ) : (
        <fieldset className="decision" disabled={disabled}>
          <label className="check"><input type="checkbox" checked={form.checked} onChange={(e) => setForm({ ...form, checked: e.target.checked })} />받는 사람이 본인인지 확인했습니다</label>
          <label>인계 방법과 장소<input maxLength={500} placeholder="유실물 센터 방문 수령" value={form.method} onChange={(e) => setForm({ ...form, method: e.target.value })} /></label>
          <label>인계 시각 (한국 시각)<input type="datetime-local" value={form.at} onChange={(e) => setForm({ ...form, at: e.target.value })} /></label>
          <button>인계 내용 확인</button>
        </fieldset>
      )}
      {problem && <p role="alert" className="error">{problem}</p>}
    </form>
  )
}
