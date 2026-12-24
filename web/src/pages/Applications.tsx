import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError, request } from '../api/client.ts'

type Status = 'SUBMITTED' | 'NEEDS_INFO' | 'APPROVED' | 'REJECTED'
type Decision = Exclude<Status, 'SUBMITTED'>
type Vehicle = { plate_number: string; taxi_type: string; capacity: number }
type Summary = { application_id: string; type: string; driver_id: string; status: Status; submitted_at: string; reviewed_at: string | null; version: number }
type Page = { items: Summary[]; page: number; size: number; total_count: number }
type Detail = Summary & {
  driver_name: string
  taxi_license_no: string | null
  reason: string | null
  requested_vehicle: Vehicle
  current_vehicle: Vehicle | null
  documents: { document_id: string; kind: string; url: string; is_owner_matched: boolean | null; result: string }[]
  previous_applications: { application_id: string; status: Status; reason: string | null; submitted_at: string }[]
}
type Props = { onExpired: () => void }

const STATUSES: Record<Status, string> = { SUBMITTED: '심사 대기', NEEDS_INFO: '보완 요청', APPROVED: '승인', REJECTED: '반려' }
const TYPES: Record<string, string> = { SIGNUP: '기사 가입', VEHICLE_CHANGE: '차량 변경' }
const TAXI_TYPES: Record<string, string> = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' }
const KINDS: Record<string, string> = { DRIVER_LICENSE: '운전면허증', TAXI_LICENSE: '택시운전자격증', VEHICLE_REGISTRATION: '차량등록증' }
const RESULTS: Record<string, string> = { PENDING: '확인 전', VERIFIED: '확인됨', RESUBMIT: '다시 받기' }
const DECISIONS: [Decision, string][] = [['APPROVED', '승인'], ['NEEDS_INFO', '보완 요청'], ['REJECTED', '반려']]

const time = (value: string) => new Date(value).toLocaleString('ko-KR', { dateStyle: 'short', timeStyle: 'short' })
const vehicleText = (vehicle: Vehicle | null) =>
  vehicle ? `${vehicle.plate_number} · ${TAXI_TYPES[vehicle.taxi_type]} · ${vehicle.capacity}명` : '없음'

function useLoad<T>(path: string, onExpired: () => void) {
  const [state, setState] = useState<{ path: string; data?: T; error?: string }>({ path })
  const [turn, setTurn] = useState(0)
  useEffect(() => {
    let active = true
    request<T>('GET', path).then(
      (data) => active && setState({ path, data }),
      (e) => {
        if (!active) return
        if (e instanceof ApiError && e.status === 401) onExpired()
        else setState({ path, error: e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.' })
      },
    )
    return () => { active = false }
  }, [path, turn, onExpired])
  const load = useCallback(() => setTurn((now) => now + 1), [])
  return { data: state.path === path ? state.data : undefined, error: state.path === path ? state.error : undefined, load }
}

export function ApplicationList({ onExpired }: Props) {
  const [filter, setFilter] = useState({ keyword: '', type: '', status: 'SUBMITTED' })
  const [page, setPage] = useState(1)
  const query = new URLSearchParams({ page: String(page), ...Object.fromEntries(Object.entries(filter).filter(([, value]) => value)) })
  const { data, error, load } = useLoad<Page>(`/applications?${query}`, onExpired)
  const pages = data ? Math.max(1, Math.ceil(data.total_count / data.size)) : 1

  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    setFilter({ keyword: String(form.get('keyword')).trim(), type: String(form.get('type')), status: String(form.get('status')) })
    setPage(1)
    load()
  }

  return (
    <>
      <h1>기사·차량 심사</h1>
      <form className="filters" onSubmit={search}>
        <label>기사번호·이름·차량번호<input name="keyword" maxLength={50} /></label>
        <label>종류
          <select name="type"><option value="">전체</option>{Object.entries(TYPES).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>
        </label>
        <label>상태
          <select name="status" defaultValue="SUBMITTED"><option value="">전체</option>{Object.entries(STATUSES).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>
        </label>
        <button>찾기</button>
      </form>
      {error && <p role="alert" className="error">{error} <button onClick={load}>다시 시도</button></p>}
      {!data && !error && <p aria-busy="true">불러오고 있어요</p>}
      {data && (
        <section className="card wide">
          <p className="sub">모두 {data.total_count}건</p>
          <table>
            <thead><tr><th>신청 시각</th><th>종류</th><th>상태</th><th>기사 ID</th><th>신청</th></tr></thead>
            <tbody>
              {data.items.map((item) => (
                <tr key={item.application_id}>
                  <td>{time(item.submitted_at)}</td><td>{TYPES[item.type]}</td><td>{STATUSES[item.status]}</td><td>{item.driver_id}</td>
                  <td><a href={`#applications/${item.application_id}`}>{item.application_id}</a></td>
                </tr>
              ))}
            </tbody>
          </table>
          {!data.items.length && <p>조건에 맞는 신청이 없어요.</p>}
          <div className="pager">
            <button disabled={page <= 1} onClick={() => setPage(page - 1)}>이전</button>
            <span>{page} / {pages}</span>
            <button disabled={page >= pages} onClick={() => setPage(page + 1)}>다음</button>
          </div>
        </section>
      )}
    </>
  )
}

export function ApplicationDetail({ id, onExpired }: Props & { id: string }) {
  const { data, error, load } = useLoad<Detail>(`/applications/${encodeURIComponent(id)}`, onExpired)
  return (
    <>
      <p><a href="#applications">← 신청 목록</a></p>
      <h1>심사 신청</h1>
      {error && <p role="alert" className="error">{error} <button onClick={load}>다시 시도</button></p>}
      {!data && !error && <p aria-busy="true">불러오고 있어요</p>}
      {data && (
        <>
          <section className="card">
            <h2>{data.driver_name} · {STATUSES[data.status]}</h2>
            <dl>
              <div><dt>종류</dt><dd>{TYPES[data.type]}</dd></div>
              <div><dt>기사 ID</dt><dd>{data.driver_id}</dd></div>
              <div><dt>신청 시각</dt><dd>{time(data.submitted_at)}</dd></div>
              <div><dt>택시운전자격번호</dt><dd>{data.taxi_license_no ?? '없음'}</dd></div>
              {data.reason && <div><dt>보완·반려 사유</dt><dd>{data.reason}</dd></div>}
              <div><dt>지금 차량</dt><dd>{vehicleText(data.current_vehicle)}</dd></div>
              <div><dt>신청한 차량</dt><dd>{vehicleText(data.requested_vehicle)}</dd></div>
            </dl>
          </section>
          <section className="card">
            <h2>서류</h2>
            <dl>
              {data.documents.map((document) => (
                <div key={document.document_id}>
                  <dt><a href={document.url} target="_blank" rel="noreferrer">{KINDS[document.kind]} 열기</a></dt>
                  <dd>{RESULTS[document.result]}</dd>
                </div>
              ))}
            </dl>
            <p className="sub">서류 링크는 5분 동안 열려요. <button className="link" onClick={load}>링크 새로 받기</button></p>
          </section>
          {data.status === 'SUBMITTED' && <DecisionForm key={data.version} detail={data} reload={load} onExpired={onExpired} />}
          {data.previous_applications.length > 0 && (
            <section className="card">
              <h2>이전 신청</h2>
              <dl>
                {data.previous_applications.map((item) => (
                  <div key={item.application_id}>
                    <dt><a href={`#applications/${item.application_id}`}>{time(item.submitted_at)}</a></dt>
                    <dd>{STATUSES[item.status]}{item.reason && ` · ${item.reason}`}</dd>
                  </div>
                ))}
              </dl>
            </section>
          )}
        </>
      )}
    </>
  )
}

function DecisionForm({ detail, reload, onExpired }: Props & { detail: Detail; reload: () => void }) {
  const [decision, setDecision] = useState<Decision>('APPROVED')
  const [reason, setReason] = useState('')
  const [resubmit, setResubmit] = useState<string[]>([])
  const [matched, setMatched] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const sent = useRef({ body: '', key: '' })
  const approve = decision === 'APPROVED'

  async function send(event: FormEvent) {
    event.preventDefault()
    const body = {
      decision, version: detail.version, reason: approve ? null : reason.trim(),
      resubmit_document_ids: decision === 'NEEDS_INFO' ? resubmit : [],
    }
    const text = JSON.stringify(body)
    if (sent.current.body !== text) sent.current = { body: text, key: crypto.randomUUID() }
    setBusy(true)
    setError('')
    try {
      await request('POST', `/applications/${encodeURIComponent(detail.application_id)}/decisions`, body, sent.current.key)
      reload()
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) onExpired()
      else setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="card decision" onSubmit={(event) => void send(event)}>
      <h2>심사 결정</h2>
      <fieldset disabled={busy}>
        <legend>결정</legend>
        {DECISIONS.map(([value, label]) => (
          <label key={value} className="check"><input type="radio" name="decision" checked={decision === value} onChange={() => setDecision(value)} />{label}</label>
        ))}
      </fieldset>
      {approve ? (
        <label className="check"><input type="checkbox" checked={matched} disabled={busy} onChange={(event) => setMatched(event.target.checked)} />서류 이름이 신청한 기사와 같아요</label>
      ) : (
        <label>기사에게 보여 줄 사유<textarea value={reason} maxLength={500} rows={3} required disabled={busy} onChange={(event) => setReason(event.target.value)} /></label>
      )}
      {decision === 'NEEDS_INFO' && (
        <fieldset disabled={busy}>
          <legend>다시 받을 서류 (고르지 않은 서류는 확인된 것으로 저장돼요)</legend>
          {detail.documents.map(({ document_id, kind }) => (
            <label key={document_id} className="check">
              <input type="checkbox" checked={resubmit.includes(document_id)}
                onChange={(event) => setResubmit(event.target.checked ? [...resubmit, document_id] : resubmit.filter((id) => id !== document_id))} />
              {KINDS[kind]}
            </label>
          ))}
        </fieldset>
      )}
      {error && <p role="alert" className="error">{error} <button type="button" className="link" onClick={reload}>최신 내용 보기</button></p>}
      <button disabled={busy || (approve ? !matched : !reason.trim())}>{busy ? '저장하고 있어요' : '결정 저장'}</button>
    </form>
  )
}
