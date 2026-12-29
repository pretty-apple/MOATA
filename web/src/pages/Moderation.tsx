import { useEffect, useRef, useState, type ReactNode } from 'react'
import type { Page } from '../api/customers.ts'
import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Facts, Failed, Filter, List, Period, Table } from '../components.tsx'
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

// 공통 표시의 ACTIVE는 '이용 중'이라 제재에 맞지 않는다
const TARGETS: Names = { CUSTOMER: '승객', DRIVER: '기사' }
const SIGNALS: Names = { NEW: '검토 대기', DISMISSED: '혐의 없음', ACTIONED: '조치함' }
const ACTIONS: Names = { WARNING: '경고', SUSPENSION: '기간 정지', CALL_LIMIT: '호출 제한' }
const SANCTIONS: Names = { ISSUED: '경고 등록', ACTIVE: '적용 중', EXPIRED: '기간 끝남', REVOKED: '철회됨' }
const APPEALS: Names = { RECEIVED: '심사 대기', UPHELD: '원조치 유지', OVERTURNED: '인용 · 조치 철회' }

const nameOf = (names: Names, code: string) => names[code] ?? code
const targetOf = (item: { target_type: string | null; target_id: string | null }) => (item.target_type ? `${nameOf(TARGETS, item.target_type)} · ${item.target_id}` : '-')

/** 기사 기간 정지는 등록된 기록만 보인다. 지금 운행이 막혀 있다는 뜻으로 읽히지 않게 한다. */
const isDriverSuspension = (s: Sanction) => s.target_type === 'DRIVER' && s.action === 'SUSPENSION'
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

function useDetail<T>() {
  const [chosen, setChosen] = useState<T>()
  const opener = useRef<HTMLButtonElement>(null)

  function openDetail(item: T, button: HTMLButtonElement) {
    opener.current = button
    setChosen(item)
  }

  useEffect(() => {
    if (chosen !== undefined || !opener.current) return
    opener.current.focus()
    opener.current = null
  }, [chosen])

  return { chosen, openDetail, onBack: () => setChosen(undefined) }
}

function Detail({ title, onBack, children }: { title: string; onBack: () => void; children: ReactNode }) {
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    heading.current?.focus()
  }, [])
  return (
    <>
      <button className="link" onClick={onBack}>목록으로</button>
      <section className="card narrow">
        <h2 ref={heading} tabIndex={-1}>{title}</h2>
        {children}
      </section>
    </>
  )
}

function Signals() {
  const { query, turn, onSearch } = useSearch('status=NEW')
  const { chosen, openDetail, onBack } = useDetail<Signal>()
  return (
    <>
      {/* 상세를 보는 동안 목록을 가리기만 해서, 돌아왔을 때 조건과 쪽이 그대로다 */}
      <section className="card" hidden={!!chosen}>
        <Filter onSearch={onSearch}>
          <Select name="status" title="상태" names={SIGNALS} first="NEW" />
          <Select name="target_type" title="대상" names={TARGETS} />
          <label>대상 ID<input name="target_id" maxLength={50} autoComplete="off" /></label>
          <Period />
        </Filter>
        <List<Signal>
          key={turn}
          path="/signals"
          query={query}
          columns={{
            '징후 ID': (s) => <button key={s.signal_id} className="link" onClick={(e) => openDetail(s, e.currentTarget)}>{s.signal_id}</button>,
            대상: targetOf,
            사유: (s) => s.reason || '-',
            상태: (s) => nameOf(SIGNALS, s.status),
            발생: (s) => time(s.raised_at),
          }}
        />
      </section>
      {chosen && (
        <Detail title="징후 상세" onBack={onBack}>
          <Facts items={{
            '징후 ID': chosen.signal_id,
            대상: targetOf(chosen),
            사유: chosen.reason || null,
            상태: nameOf(SIGNALS, chosen.status),
            발생: time(chosen.raised_at),
          }} />
          <h2>근거</h2>
          <Table<Evidence>
            name="근거"
            items={chosen.evidence}
            columns={{
              종류: (e) => label(e.type ?? null),
              ID: (e) => e.id ?? '-',
              내용: (e) => e.summary ?? '-',
            }}
          />
          {chosen.target_type && chosen.target_id && (
            <p><a href={`#moderation/sanctions?${new URLSearchParams({ target_type: chosen.target_type, target_id: chosen.target_id })}`}>이 대상의 제재 이력 보기</a></p>
          )}
        </Detail>
      )}
    </>
  )
}

function SanctionFacts({ sanction }: { sanction: Sanction }) {
  return (
    <>
      <Facts items={{
        '제재 ID': sanction.sanction_id,
        대상: targetOf(sanction),
        조치: actionOf(sanction),
        상태: statusOf(sanction),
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

function Sanctions({ given }: { given: URLSearchParams }) {
  const type = given.get('target_type') ?? ''
  const target = { type: Object.hasOwn(TARGETS, type) ? type : '', id: given.get('target_id')?.trim() ?? '' }
  const first = new URLSearchParams()
  if (target.type) first.set('target_type', target.type)
  if (target.id) first.set('target_id', target.id)
  const { query, turn, onSearch } = useSearch(first.toString())
  const { chosen, openDetail, onBack } = useDetail<Sanction>()
  return (
    <>
      <section className="card" hidden={!!chosen}>
        <Filter onSearch={onSearch}>
          <Select name="action" title="조치" names={ACTIONS} />
          <Select name="status" title="상태" names={{ ...SANCTIONS, ACTIVE: '적용 중·등록됨' }} />
          <Select name="target_type" title="대상" names={TARGETS} first={target.type} />
          <label>대상 ID<input name="target_id" maxLength={50} autoComplete="off" defaultValue={target.id} /></label>
          <Period />
        </Filter>
        <List<Sanction>
          key={turn}
          path="/sanctions"
          query={query}
          columns={{
            '제재 ID': (s) => <button key={s.sanction_id} className="link" onClick={(e) => openDetail(s, e.currentTarget)}>{s.sanction_id}</button>,
            대상: targetOf,
            조치: actionOf,
            상태: statusOf,
            사유: (s) => s.reason ?? '-',
            시작: (s) => time(s.starts_at),
            종료: (s) => time(s.ends_at),
          }}
        />
      </section>
      {chosen && (
        <Detail title="제재 상세" onBack={onBack}>
          <SanctionFacts sanction={chosen} />
          <p><a href={`#moderation/appeals?${new URLSearchParams({ sanction_id: chosen.sanction_id })}`}>이 제재의 이의 신청 보기</a></p>
        </Detail>
      )}
    </>
  )
}

function Original({ sanctionId }: { sanctionId: string }) {
  const query = new URLSearchParams({ sanction_id: sanctionId })
  const { data, error, retry } = useFetch<Page<Sanction>>(`/sanctions?${query}`)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">원조치를 불러오고 있어요</p>
  const sanction = data.items[0]
  if (sanction?.sanction_id === sanctionId) return <SanctionFacts sanction={sanction} />
  return (
    <>
      <Facts items={{ '제재 ID': sanctionId }} />
      <p role="status">해당 제재 ID의 원조치를 찾을 수 없습니다.</p>
    </>
  )
}

function Appeals({ given }: { given: URLSearchParams }) {
  const sanctionId = given.get('sanction_id')?.trim() ?? ''
  // 제재 상세에서 넘어오면 그 제재의 이의를 상태와 관계없이 모두 보인다
  const status = sanctionId ? '' : 'RECEIVED'
  const { query, turn, onSearch } = useSearch(sanctionId ? new URLSearchParams({ sanction_id: sanctionId }).toString() : 'status=RECEIVED')
  const { chosen, openDetail, onBack } = useDetail<Appeal>()
  return (
    <>
      <section className="card" hidden={!!chosen}>
        <Filter onSearch={onSearch}>
          <Select name="status" title="상태" names={APPEALS} first={status} />
          <label>제재 ID<input name="sanction_id" maxLength={50} autoComplete="off" defaultValue={sanctionId} /></label>
          <Period />
        </Filter>
        <List<Appeal>
          key={turn}
          path="/appeals"
          query={query}
          columns={{
            '이의 ID': (a) => <button key={a.appeal_id} className="link" onClick={(e) => openDetail(a, e.currentTarget)}>{a.appeal_id}</button>,
            '제재 ID': (a) => a.sanction_id,
            '고객 ID': (a) => a.customer_id ?? '-',
            내용: (a) => a.grounds,
            상태: (a) => nameOf(APPEALS, a.status),
            접수: (a) => time(a.received_at),
            결정: (a) => time(a.decided_at),
          }}
        />
      </section>
      {chosen && (
        <Detail title="이의 신청 상세" onBack={onBack}>
          <Facts items={{
            '이의 ID': chosen.appeal_id,
            '고객 ID': chosen.customer_id,
            내용: chosen.grounds,
            상태: nameOf(APPEALS, chosen.status),
            접수: time(chosen.received_at),
            '검토자 ID': chosen.reviewer_id,
            결정: time(chosen.decided_at),
          }} />
          <h2>원조치</h2>
          <Original sanctionId={chosen.sanction_id} />
        </Detail>
      )}
    </>
  )
}

const TABS: { hash: string; name: string; view: (given: URLSearchParams) => ReactNode }[] = [
  { hash: 'signals', name: '이상 징후', view: () => <Signals /> },
  { hash: 'sanctions', name: '제재 이력', view: (given) => <Sanctions given={given} /> },
  { hash: 'appeals', name: '이의 신청', view: (given) => <Appeals given={given} /> },
]

/** 조회만 한다. 주소는 #moderation/탭?조건이고, 주소가 바뀌면 App이 화면을 새로 만든다. */
export default function Moderation({ id = '' }: { id?: string }) {
  const [hash, search] = id.split('?')
  const tab = TABS.find((t) => t.hash === hash) ?? TABS[0]
  return (
    <>
      <h1>이상 징후·제재</h1>
      <p className="sub">이상 징후와 근거, 제재 이력, 이의 신청을 확인합니다. 이 화면에서는 조회만 할 수 있습니다.</p>
      <div className="tabs" role="group" aria-label="보기">
        {TABS.map((t) => <button key={t.hash} className="tab" aria-pressed={t === tab} onClick={() => { window.location.hash = `moderation/${t.hash}` }}>{t.name}</button>)}
      </div>
      {tab.view(new URLSearchParams(search))}
    </>
  )
}
