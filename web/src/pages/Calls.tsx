import { useState } from 'react'
import { summaryOf, proposalOf } from '../api/call-display.ts'
import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Back, Badge, Facts, Failed, Filter, Icon, List } from '../components.tsx'
import { label, seconds, time, tone } from '../labels.ts'

type Call = {
  call_id: string; call_no: string; call_status?: string; status?: string; headcount?: number; mode: string; requested_at: string; wait_limit_at: string | null
  active_proposal_id: string | null; passenger_count?: number | null; trip_id?: string | null; trip?: { trip_id: string } | null
}
type Attempt = {
  attempt_no: number; driver_id: string; vehicle_id: string; decision: string | null; decline_reason: string | null; close_reason: string | null
  requested_at: string; replied_at: string | null
}
type Proposal = {
  proposal_id: string; version: number; proposal_status: string; close_reason: string | null; representative_decision: string | null
  pickup_at: string; hold_expires_at: string; bay_id: string | null; bay_status: string | null; driver_requests: Attempt[]
}
type Detail = Call & {
  requested_zone_name?: string; final_pickup?: { name: string; bay_name: string } | null
  is_reassigned?: boolean; end_reason?: string | null; agreed_cap_krw?: number | null
  condition?: { taxi_type: string; walk_limit_minutes: number | null; wait_limit_minutes: number | null } | null
  proposals?: Proposal[]; proposal?: { proposal_id: string; status: string; version: number } | null
  attempts?: Attempt[]
}
type DispatchEvent = { proposal_id: string; kind: string; actor?: string; actor_type?: string; version?: number; reason: string | null; created_at?: string; occurred_at?: string; pickup_name?: string; pickup_at?: string; notified_at: string | null }
type CallEvent = { before_status: string | null; after_status: string; reason: string | null; actor?: string; actor_type?: string; occurred_at: string }
type TripEvent = { event_type: string; reason: string | null; actor?: string; actor_type?: string; occurred_at: string }

const callStatus = (code: string | null) => code === 'REQUESTED' ? '배차 대기' : label(code)
const Status = ({ code }: { code: string | null }) => <Badge code={code} text={callStatus(code)} />
const STATUSES = ['REQUESTED', 'PROVISIONAL', 'CONFIRMED', 'BOARDED', 'COMPLETED', 'CANCELED', 'UNMATCHED', 'NO_SHOW']
const DISPATCH_BAD = /DECLINED|TIMEOUT|SHIFT_ENDED/
const words = (...pairs: string[]) => pairs.flatMap((name, i) => (i % 2 || pairs[i + 1] === '-' ? [] : [`${name}: ${pairs[i + 1]}`])).join(' · ')
const people = (count: number | null) => (count === null ? '-' : `${count}명`)
const tripLink = (id: string | null) => (id ? <a href={`#trips/${id}`}>{id}</a> : '없음')

export function Calls() {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <h1>호출·배정 조회</h1>
      <p className="sub">호출마다 배정 제안, 기사 응답, 운행을 확인합니다.</p>
      <Filter onSearch={onSearch}>
        <label>호출 번호 또는 ID<input name="keyword" maxLength={50} placeholder="C-1042" /></label>
        <label>상태<select name="status"><option value="">전체</option>{STATUSES.map((code) => <option key={code} value={code}>{callStatus(code)}</option>)}</select></label>
      </Filter>
      <section className="card">
        <List<Call>
          key={turn}
          path="/calls"
          title="호출 목록"
          icon="route"
          query={query}
          columns={{
            '호출 번호': (c) => <a href={`#calls/${c.call_id}`}>{c.call_no}</a>,
            '접수 시각': (c) => time(c.requested_at),
            인원: (c) => people(summaryOf(c).people),
            상태: (c) => <Status code={summaryOf(c).status} />,
            운행: (c) => c.trip_id === undefined && !c.trip ? '-' : tripLink(summaryOf(c).tripId),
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
      <Back to="#calls">호출 목록으로</Back>
      <CallView key={turn} id={id} onRefresh={() => setTurn(turn + 1)} />
    </>
  )
}

function CallView({ id, onRefresh }: { id: string; onRefresh: () => void }) {
  const path = `/calls/${encodeURIComponent(id)}`
  const { data, error, retry } = useFetch<Detail>(path)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  if (data.call_id !== id) return <Failed message="선택한 호출을 다시 확인해 주세요." retry={retry} />
  const summary = summaryOf(data)
  const tripId = summary.tripId
  const pickup = data.final_pickup
  return (
    <>
      <div className="head">
        <h1>호출 {data.call_no}</h1>
        <button className="soft" onClick={onRefresh}><Icon name="refresh" />새로고침</button>
      </div>
      <div className="columns">
        <section className="card narrow">
          <h2><Icon name="route" />신청 내용 <Status code={summary.status} /></h2>
          <Facts items={{
            '호출 ID': data.call_id,
            인원: people(summary.people),
            '접수 시각': time(data.requested_at),
            '대기 마감': time(data.wait_limit_at),
            운행: tripLink(tripId),
            '운행의 배정 제안': !tripId ? '없음' : proposalOf(data) ?? '확인되지 않음',
            '신청 승차장': data.requested_zone_name ?? '-',
            '최종 승차장': pickup ? [pickup.name, pickup.bay_name].filter(Boolean).join(' · ') : '-',
            재배정: data.is_reassigned == null ? '-' : data.is_reassigned ? '있음' : '없음',
            차종: label(data.condition?.taxi_type ?? null),
            '도보 제한': data.condition?.walk_limit_minutes != null ? data.condition.walk_limit_minutes + '분' : '-',
            '대기 제한': data.condition?.wait_limit_minutes != null ? data.condition.wait_limit_minutes + '분' : '-',
            '동의한 상한': data.agreed_cap_krw != null ? data.agreed_cap_krw.toLocaleString('ko-KR') + '원' : '-',
            '종료 사유': label(data.end_reason ?? null),
          }} />
        </section>
        <section className="card">
          <List<CallEvent>
            path={`${path}/events`}
            title="호출 상태 이력"
            icon="history"
            moment={(e) => ({
              at: time(e.occurred_at),
              title: `${callStatus(e.before_status)} → ${callStatus(e.after_status)}`,
              sub: words('한 사람', label(e.actor_type ?? e.actor ?? null), '사유', label(e.reason)),
              look: tone(e.after_status),
            })}
          />
        </section>
      </div>
      <section className="card">
        <h2><Icon name="taxi" />배정 제안 비교</h2>
        {data.proposals?.length ? <Proposals proposals={data.proposals} /> : data.proposal ? <>
          <p>{data.proposal.proposal_id} v{data.proposal.version} · {label(data.proposal.status)}</p>
          <ol>{data.attempts?.map(a => <li key={a.attempt_no}><AttemptView attempt={a} /></li>)}</ol>
        </> : <p className="sub">아래 배차 이력에서 제안별 변경 내용을 확인하세요.</p>}
      </section>
      <section className="card">
        <List<DispatchEvent>
          path={`${path}/dispatch-events`}
          title="배차 이력"
          icon="history"
          moment={(e) => ({
            at: time(e.created_at ?? e.occurred_at ?? null),
            title: label(e.kind),
            sub: words(
              '한 사람', label(e.actor_type ?? e.actor ?? null), '제안', e.version == null ? e.proposal_id : e.proposal_id + ' v' + e.version, '승차장', e.pickup_name ?? '-',
              '승차 예정', time(e.pickup_at ?? null), '사유', label(e.reason),
              // 내부 처리 시각이다. 고객에게 알렸다는 뜻이 아니다
              '처리 기록', e.notified_at ? seconds(e.notified_at) : '기록 없음',
            ),
            look: DISPATCH_BAD.test(e.kind) ? 'bad' : 'primary',
          })}
        />
      </section>
      {tripId && (
        <section className="card">
          <List<TripEvent>
            path={`/trips/${encodeURIComponent(tripId)}/events`}
            title="운행 이력"
            icon="taxi"
            moment={(e) => ({ at: time(e.occurred_at), title: label(e.event_type), sub: words('한 사람', label(e.actor_type ?? e.actor ?? null), '사유', label(e.reason)), look: tone(e.event_type) === 'bad' ? 'bad' : 'primary' })}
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
              <td className="first">{p.proposal_id} v{p.version}</td>
              <td><Badge code={p.proposal_status} /></td>
              <td>{time(p.pickup_at)}</td>
              <td>{p.bay_id ?? '-'} <span className="sub">{label(p.bay_status)}</span></td>
              <td>{p.representative_decision ? label(p.representative_decision) : '응답 전'}</td>
              <td>{!p.driver_requests?.length ? '없음' : <ol>{p.driver_requests.map((a) => <li key={a.attempt_no}><AttemptView attempt={a} /></li>)}</ol>}</td>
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
      <span className="sub">기사 {a.driver_id} · 차량 {a.vehicle_id ?? '-'} · {seconds(a.requested_at)} 요청{a.replied_at && ` · ${seconds(a.replied_at)} 응답`}</span>
    </>
  )
}
