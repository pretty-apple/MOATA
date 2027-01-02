import { useRef, useState, type FormEvent } from 'react'
import { ApiError, request } from '../api/client.ts'
import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Back, Badge, Facts, Failed, Filter, Icon, List } from '../components.tsx'
import { label, time, tone } from '../labels.ts'

type Decision = 'APPROVED' | 'NEEDS_INFO' | 'REJECTED'
type Vehicle = { plate_number: string; taxi_type: string; capacity: number; ownership: string; company_name: string | null; model: string | null; color: string | null }
type Summary = { application_id: string; type: string; driver_id: string; status: string; submitted_at: string; reviewed_at: string | null; version: number }
type Detail = Summary & {
  driver_name: string
  taxi_license_no: string | null
  reason: string | null
  requested_vehicle: Vehicle
  current_vehicle: Vehicle | null
  sharing_drivers: { driver_id: string; driver_name: string; affiliation: string | null }[]
  documents: { document_id: string; kind: string; url: string; is_owner_matched: boolean | null; result: string }[]
  previous_applications: { application_id: string; status: string; reason: string | null; submitted_at: string }[]
}

const DECISIONS: [Decision, string][] = [['APPROVED', '승인'], ['NEEDS_INFO', '보완 요청'], ['REJECTED', '반려']]
const REASONS = ['사진이 흐려서 글자를 읽을 수 없어요.', '서류 이름이 신청한 기사와 달라요.', '서류 유효기간이 지났어요.', '얼굴 사진에 얼굴이 잘 보이지 않아요.', '차량등록증의 차량번호가 신청 내용과 달라요.', '차량등록증의 소유자가 소속 회사와 달라요.', '주민등록번호 뒷자리를 가리고 다시 올려 주세요.']
const options = (codes: string[]) => codes.map((code) => <option key={code} value={code}>{label(code)}</option>)
const vehicleText = (vehicle: Vehicle | null) => vehicle && [label(vehicle.ownership), vehicle.company_name, vehicle.plate_number, label(vehicle.taxi_type), `${vehicle.capacity}명`, vehicle.color, vehicle.model].filter(Boolean).join(' · ')

export function ApplicationList() {
  const { query, turn, onSearch } = useSearch('status=SUBMITTED')
  return (
    <>
      <h1>기사·차량 심사</h1>
      <p className="sub">기사 가입과 차량 변경 신청을 확인하고 결정합니다.</p>
      <Filter onSearch={onSearch}>
        <label>검색어<input name="keyword" maxLength={50} placeholder="기사번호, 이름, 차량번호" /></label>
        <label>종류<select name="type"><option value="">전체</option>{options(['SIGNUP', 'VEHICLE_CHANGE'])}</select></label>
        <label>상태<select name="status" defaultValue="SUBMITTED"><option value="">전체</option>{options(['SUBMITTED', 'NEEDS_INFO', 'APPROVED', 'REJECTED'])}</select></label>
      </Filter>
      <section className="card">
        <List<Summary>
          key={turn}
          path="/applications"
          title="심사 신청 목록"
          icon="receipt"
          query={query}
          columns={{
            '신청 시각': (a) => <a href={`#applications/${a.application_id}`}>{time(a.submitted_at)}</a>,
            종류: (a) => label(a.type),
            상태: (a) => <Badge code={a.status} />,
            '기사 ID': (a) => a.driver_id,
            '신청 ID': (a) => a.application_id,
          }}
        />
      </section>
    </>
  )
}

export function ApplicationDetail({ id }: { id: string }) {
  const { data, error, retry, reload } = useFetch<Detail>(`/applications/${encodeURIComponent(id)}`)
  return (
    <>
      <Back to="#applications">신청 목록으로</Back>
      <h1>심사 신청</h1>
      {error ? <Failed message={error} retry={retry} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <>
          <div className="columns">
            <div>
              <section className="card narrow">
                <h2><Icon name="people" />{data.driver_name} <span role="status" className={`badge ${tone(data.status)}`}>{label(data.status)}</span></h2>
                <Facts items={{
                  종류: label(data.type),
                  '기사 ID': data.driver_id,
                  '신청 시각': time(data.submitted_at),
                  택시운전자격번호: data.taxi_license_no,
                  ...(data.reason && { '보완·반려 사유': data.reason }),
                  '지금 차량': vehicleText(data.current_vehicle),
                  '신청한 차량': vehicleText(data.requested_vehicle),
                  ...(data.sharing_drivers.length > 0 && { '같은 차를 쓰는 기사': data.sharing_drivers.map((d) => `${d.driver_name}(${d.affiliation ?? '소속 없음'})`).join(', ') }),
                }} />
              </section>
              <section className="card narrow">
                <h2><Icon name="receipt" />서류</h2>
                <ul className="documents">
                  {data.documents.map((document) => (
                    <li key={document.url}>
                      <a href={document.url} target="_blank" rel="noreferrer">
                        <img src={document.url} alt="" onError={(event) => { event.currentTarget.hidden = true }} />
                        {label(document.kind)} 크게 보기
                      </a>
                      <Badge code={document.result} />
                    </li>
                  ))}
                </ul>
                <p className="sub">서류 링크는 5분 동안 열려요. <button className="link" onClick={reload}>링크 새로 받기</button></p>
              </section>
            </div>
            <div>
              {data.status === 'SUBMITTED' && <DecisionForm key={data.version} detail={data} reload={reload} />}
              {data.previous_applications.length > 0 && (
                <section className="card narrow">
                  <h2><Icon name="history" />이전 신청</h2>
                  <dl>
                    {data.previous_applications.map((item) => (
                      <div key={item.application_id}>
                        <dt><a href={`#applications/${item.application_id}`}>{time(item.submitted_at)}</a></dt>
                        <dd>{label(item.status)}{item.reason && ` · ${item.reason}`}</dd>
                      </div>
                    ))}
                  </dl>
                </section>
              )}
            </div>
          </div>
        </>
      )}
    </>
  )
}

function DecisionForm({ detail, reload }: { detail: Detail; reload: () => void }) {
  const [decision, setDecision] = useState<Decision>('APPROVED')
  const [reason, setReason] = useState('')
  const [resubmit, setResubmit] = useState<string[]>([])
  const [matched, setMatched] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const sent = useRef({ body: '', key: '' })
  const approve = decision === 'APPROVED'
  const isCompany = detail.requested_vehicle.ownership === 'CORPORATE'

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
      setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
      setBusy(false)
    }
  }

  return (
    <form className="card narrow decision" onSubmit={(event) => void send(event)}>
      <h2><Icon name="shield" />심사 결정</h2>
      <fieldset disabled={busy}>
        <legend>결정</legend>
        <div className="segment">
          {DECISIONS.map(([value, label]) => (
            <label key={value} className="check"><input type="radio" name="decision" checked={decision === value} onChange={() => setDecision(value)} />{label}</label>
          ))}
        </div>
      </fieldset>
      {approve ? (
        <label className="check"><input type="checkbox" checked={matched} disabled={busy} onChange={(event) => setMatched(event.target.checked)} />{isCompany ? `면허증과 자격증 이름은 기사와, 차량등록증 소유자는 ${detail.requested_vehicle.company_name}와(과) 같아요` : '서류 이름이 신청한 기사와 같아요'}</label>
      ) : (
        <>
          <label>기사에게 보여 줄 사유<textarea value={reason} maxLength={500} rows={3} required disabled={busy} onChange={(event) => setReason(event.target.value)} /></label>
          <div className="reasons" role="group" aria-label="자주 쓰는 사유">
            {REASONS.map((one) => (
              <button key={one} type="button" className="tab" disabled={busy || reason.includes(one) || reason.length + one.length >= 500}
                onClick={() => setReason(`${reason.trim()} ${one}`.trim())}>{one}</button>
            ))}
          </div>
        </>
      )}
      {decision === 'NEEDS_INFO' && (
        <fieldset disabled={busy}>
          <legend>다시 받을 서류 (고르지 않은 서류는 확인된 것으로 저장돼요)</legend>
          {detail.documents.map(({ document_id, kind }) => (
            <label key={document_id} className="check">
              <input type="checkbox" checked={resubmit.includes(document_id)}
                onChange={(event) => setResubmit(event.target.checked ? [...resubmit, document_id] : resubmit.filter((id) => id !== document_id))} />
              {label(kind)}
            </label>
          ))}
        </fieldset>
      )}
      {error && <p role="alert" className="error">{error} <button type="button" className="link" onClick={reload}>최신 내용 보기</button></p>}
      <button disabled={busy || (approve ? !matched : !reason.trim())}>{busy ? '저장하고 있어요' : <><Icon name="check" />결정 저장</>}</button>
    </form>
  )
}
