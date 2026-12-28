import { useState } from 'react'
import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Facts, Failed, Filter, List } from '../components.tsx'
import { label, seconds, time } from '../labels.ts'

type Call = {
  call_id: string; call_no: string; call_status: string; mode: string; requested_at: string; wait_limit_at: string | null
  active_proposal_id: string | null; passenger_count: number | null; trip_id: string | null
}
type Attempt = {
  attempt_no: number; driver_id: string; vehicle_id: string; decision: string | null; decline_reason: string | null; close_reason: string | null
  requested_at: string; replied_at: string | null
}
type Proposal = {
  proposal_id: string; version: number; proposal_status: string; close_reason: string | null; representative_decision: string | null
  pickup_at: string; hold_expires_at: string; bay_id: string | null; bay_status: string | null; driver_requests: Attempt[]
}
type Detail = Call & { version: number; state_version: number; agreed_cap_krw: number | null; proposals: Proposal[] }
type DispatchEvent = { proposal_id: string; kind: string; actor: string; version: number; reason: string | null; created_at: string; notified_at: string | null }
type CallEvent = { before_status: string | null; after_status: string; reason: string | null; actor: string; occurred_at: string }
type TripEvent = { event_type: string; reason: string | null; actor: string; occurred_at: string }

const callStatus = (code: string | null) => code === 'REQUESTED' ? '배차 대기' : label(code)
const STATUSES = ['REQUESTED', 'PROVISIONAL', 'CONFIRMED', 'BOARDED', 'COMPLETED', 'CANCELED', 'UNMATCHED', 'NO_SHOW']
const people = (count: number | null) => (count === null ? '-' : `${count}명`)
const tripLink = (id: string | null) => (id ? <a href={`#trips/${id}`}>{id}</a> : '없음')

export function Calls() {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <h1>호출·배정 조회</h1>
      <p className="sub">호출마다 배정 제안, 기사 응답, 운행을 확인합니다.</p>
      <section className="card">
        <Filter onSearch={onSearch}>
          <label>호출 번호 또는 ID<input name="keyword" maxLength={50} placeholder="C-1042" /></label>
          <label>상태<select name="status"><option value="">전체</option>{STATUSES.map((code) => <option key={code} value={code}>{callStatus(code)}</option>)}</select></label>
        </Filter>
        <List<Call>
          key={turn}
          path="/calls"
          query={query}
          columns={{
            '호출 번호': (c) => <a href={`#calls/${c.call_id}`}>{c.call_no}</a>,
            '접수 시각': (c) => time(c.requested_at),
            인원: (c) => people(c.passenger_count),
            상태: (c) => callStatus(c.call_status),
            운행: (c) => tripLink(c.trip_id),
          }}
        />
      </section>
    </>
  )
}

export function CallDetail({ id }: { id: string }) {
  const [turn, setTurn] = useState(0)
  return (
    <>
      <a href="#calls">호출 목록으로</a>
      <CallView key={turn} id={id} onRefresh={() => setTurn(turn + 1)} />
    </>
  )
}

function CallView({ id, onRefresh }: { id: string; onRefresh: () => void }) {
  const path = `/calls/${encodeURIComponent(id)}`
  const { data, error, retry } = useFetch<Detail>(path)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  const confirmed = data.proposals.filter((p) => p.proposal_status === 'CONFIRMED')
  return (
    <>
      <h1>호출 {data.call_no}</h1>
      <p><button className="soft" onClick={onRefresh}>새로고침</button></p>
      <section className="card narrow">
        <Facts items={{
          '호출 ID': data.call_id,
          상태: callStatus(data.call_status),
          인원: people(data.passenger_count),
          '접수 시각': time(data.requested_at),
          '대기 마감': time(data.wait_limit_at),
          운행: tripLink(data.trip_id),
          '운행의 배정 제안': !data.trip_id ? '없음' : confirmed.length === 1 ? confirmed[0].proposal_id : '확인되지 않음',
        }} />
      </section>
      <section className="card">
        <h2>배정 제안 비교</h2>
        {data.proposals.length === 0 ? <p className="sub">아직 만들어진 제안이 없습니다.</p> : <Proposals proposals={data.proposals} />}
      </section>
      <section className="card">
        <h2>배차 이력</h2>
        <List<DispatchEvent>
          path={`${path}/dispatch-events`}
          columns={{
            시각: (e) => time(e.created_at),
            내용: (e) => label(e.kind),
            '한 사람': (e) => label(e.actor),
            제안: (e) => `${e.proposal_id} v${e.version}`,
            사유: (e) => label(e.reason),
            // 내부 처리 시각이다. 고객에게 알렸다는 뜻이 아니다
            '처리 기록': (e) => (e.notified_at ? seconds(e.notified_at) : '기록 없음'),
          }}
        />
      </section>
      <section className="card">
        <h2>호출 상태 이력</h2>
        <List<CallEvent>
          path={`${path}/events`}
          columns={{
            시각: (e) => time(e.occurred_at),
            변경: (e) => `${callStatus(e.before_status)} → ${callStatus(e.after_status)}`,
            '한 사람': (e) => label(e.actor),
            사유: (e) => label(e.reason),
          }}
        />
      </section>
      {data.trip_id && (
        <section className="card">
          <h2>운행 이력</h2>
          <List<TripEvent>
            path={`/trips/${encodeURIComponent(data.trip_id)}/events`}
            columns={{
              시각: (e) => time(e.occurred_at),
              내용: (e) => label(e.event_type),
              '한 사람': (e) => label(e.actor),
              사유: (e) => label(e.reason),
            }}
          />
        </section>
      )}
    </>
  )
}

function Proposals({ proposals }: { proposals: Proposal[] }) {
  return (
    <div className="scroll" tabIndex={0} role="region" aria-label="배정 제안">
      <table>
        <thead><tr>{['제안', '상태', '승차 시각', '정차 칸', '우리 대표', '기사 요청', '종료 사유'].map((name) => <th key={name} scope="col">{name}</th>)}</tr></thead>
        <tbody>
          {proposals.map((p) => (
            <tr key={`${p.proposal_id}/${p.version}`}>
              <td>{p.proposal_id} v{p.version}</td>
              <td>{label(p.proposal_status)}</td>
              <td>{time(p.pickup_at)}</td>
              <td>{p.bay_id ?? '-'} <span className="sub">{label(p.bay_status)}</span></td>
              <td>{p.representative_decision ? label(p.representative_decision) : '응답 전'}</td>
              <td>{p.driver_requests.length === 0 ? '없음' : <ol>{p.driver_requests.map((a) => <li key={a.attempt_no}><AttemptView attempt={a} /></li>)}</ol>}</td>
              <td>{label(p.close_reason)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function AttemptView({ attempt: a }: { attempt: Attempt }) {
  const result = a.decision ?? a.close_reason
  return (
    <>
      {result ? label(result) : '응답 대기'}{a.decline_reason && ` · ${label(a.decline_reason)}`}
      <br />
      <span className="sub">기사 {a.driver_id} · 차량 {a.vehicle_id} · {seconds(a.requested_at)} 요청{a.replied_at && ` · ${seconds(a.replied_at)} 응답`}</span>
    </>
  )
}
