import { Fragment, useState, type ReactNode } from 'react'
import type { Operator } from '../api/client.ts'
import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Back, Badge, Facts, Failed, Filter, Icon, List, Period } from '../components.tsx'
import { label, time } from '../labels.ts'

type Driver = { driver_id: string; driver_no: string; display_name: string; affiliation: string | null; approval_status: string; account_status: string; duty_status: string; plate_number: string | null }
type Vehicle = { registration_id: string; plate_number: string; taxi_type: string; capacity: number }
type Detail = Driver & { phone: string; approved_at: string | null; vehicle: Vehicle | null }
type Application = { application_id: string; type: string; status: string; submitted_at: string; reviewed_at: string | null }
type Call = { proposal_id: string; attempt_no: number; call_ids: string[]; decision: string | null; requested_at: string; replied_at: string | null }
type Case = { case_no: string; kind: string; summary: string; status: string; priority: string; relation: string; sanction_id: string | null; created_at: string }
type Trip = { trip_id: string; trip_no: string; status: string; plate_number: string; party_count: number; passenger_count: number; assigned_at: string; ended_at: string | null }
type Registration = Vehicle & { valid_from: string; valid_to: string | null }

const ACCOUNT = ['PENDING', 'ACTIVE', 'SUSPENDED', 'WITHDRAWN']
const DUTY = ['OFFLINE', 'ONLINE', 'ASSIGNED', 'ON_TRIP']

function Choice({ name, title, codes }: { name: string; title: string; codes: string[] }) {
  return (
    <label>
      {title}
      <select name={name}>
        <option value="">전체</option>
        {codes.map((code) => <option key={code} value={code}>{label(code)}</option>)}
      </select>
    </label>
  )
}

export function Drivers() {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <h1>기사·차량</h1>
      <p className="sub">기사번호, 이름, 차량번호로 기사를 찾습니다.</p>
      <Filter onSearch={onSearch}>
        <label>검색어<input name="keyword" maxLength={50} placeholder="D-0077, 이름, 차량번호" /></label>
        <label>소속<input name="affiliation" maxLength={50} /></label>
        <Choice name="account_status" title="계정" codes={ACCOUNT} />
        <Choice name="duty_status" title="근무" codes={DUTY} />
      </Filter>
      <section className="card">
        <List<Driver>
          key={turn}
          path="/drivers"
          title="기사 목록"
          icon="taxi"
          query={query}
          columns={{
            기사번호: (d) => <a href={`#drivers/${d.driver_id}`}>{d.driver_no}</a>,
            이름: (d) => d.display_name,
            소속: (d) => d.affiliation ?? '-',
            차량번호: (d) => d.plate_number ?? '-',
            심사: (d) => <Badge code={d.approval_status} />,
            계정: (d) => <Badge code={d.account_status} />,
            근무: (d) => <Badge code={d.duty_status} />,
          }}
        />
      </section>
    </>
  )
}

function Searched({ filter, children }: { filter: ReactNode; children: (query: string) => ReactNode }) {
  const { query, turn, onSearch } = useSearch()
  return <><Filter onSearch={onSearch}>{filter}</Filter><Fragment key={turn}>{children(query)}</Fragment></>
}

const TABS: { name: string; permission?: string; view: (path: string, operator: Operator) => ReactNode }[] = [
  {
    name: '차량 등록',
    view: (path) => (
      <Searched filter={<label>이때 등록된 차량<input type="datetime-local" name="at" max="9999-12-30T00:00" /></label>}>
        {(query) => (
          <List<Registration> path={`${path}/vehicle-registrations`} title="차량 등록" icon="taxi" query={query}
            columns={{
              차량번호: (r) => r.plate_number,
              차종: (r) => label(r.taxi_type),
              정원: (r) => `${r.capacity}명`,
              시작: (r) => time(r.valid_from),
              끝: (r) => (r.valid_to ? time(r.valid_to) : '지금 사용 중'),
            }} />
        )}
      </Searched>
    ),
  },
  {
    name: '심사',
    view: (path, operator) => (
      <List<Application> path={`${path}/applications`} title="심사 신청" icon="receipt"
        columns={{
          '신청 ID': (a) => (operator.permissions.includes('DRIVER_REVIEW') ? <a href={`#applications/${a.application_id}`}>{a.application_id}</a> : a.application_id),
          종류: (a) => label(a.type),
          상태: (a) => <Badge code={a.status} />,
          제출: (a) => time(a.submitted_at),
          심사: (a) => time(a.reviewed_at),
        }} />
    ),
  },
  {
    name: '운행',
    view: (path) => (
      <Searched filter={<Period />}>
        {(query) => (
          <List<Trip> path={`${path}/trips`} title="운행 이력" icon="route" query={query}
            columns={{
              운행번호: (t) => <a href={`#trips/${t.trip_id}`}>{t.trip_no}</a>,
              상태: (t) => <Badge code={t.status} />,
              차량번호: (t) => t.plate_number,
              일행: (t) => `${t.party_count}팀`,
              탑승: (t) => `${t.passenger_count}명`,
              배정: (t) => time(t.assigned_at),
              종료: (t) => time(t.ended_at),
            }} />
        )}
      </Searched>
    ),
  },
  {
    name: '호출 응답',
    view: (path) => (
      <Searched filter={<Period />}>
        {(query) => (
          <List<Call> path={`${path}/calls`} title="호출 응답" icon="headset" query={query}
            columns={{
              '제안 ID': (c) => c.proposal_id,
              차수: (c) => c.attempt_no,
              '호출 ID': (c) => c.call_ids.join(', '),
              응답: (c) => <Badge code={c.decision} text={c.decision ? label(c.decision) : '응답 없음'} />,
              요청: (c) => time(c.requested_at),
              '응답 시각': (c) => time(c.replied_at),
            }} />
        )}
      </Searched>
    ),
  },
  {
    name: '신고',
    permission: 'CASE_READ',
    view: (path) => (
      <Searched filter={<Period />}>
        {(query) => (
          <List<Case> path={`${path}/cases`} title="신고 이력" icon="warn" query={query}
            columns={{
              접수번호: (c) => c.case_no,
              종류: (c) => label(c.kind),
              내용: (c) => c.summary,
              관계: (c) => label(c.relation),
              상태: (c) => <Badge code={c.status} />,
              중요도: (c) => <Badge code={c.priority} />,
              '조치 ID': (c) => c.sanction_id ?? '없음',
              접수: (c) => time(c.created_at),
            }} />
        )}
      </Searched>
    ),
  },
]

export function DriverDetail({ id, operator }: { id: string; operator: Operator }) {
  const path = `/drivers/${encodeURIComponent(id)}`
  const { data, error, retry } = useFetch<Detail>(path)
  const tabs = TABS.filter((t) => !t.permission || operator.permissions.includes(t.permission))
  const [tab, setTab] = useState(tabs[0])

  return (
    <>
      <Back to="#drivers">기사 목록으로</Back>
      {error ? <Failed message={error} retry={retry} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <>
          <h1>{data.display_name} <small>{data.driver_no}</small></h1>
          <section className="card narrow">
            <h2><Icon name="taxi" />기사 정보</h2>
            <Facts items={{
              휴대폰: data.phone,
              소속: data.affiliation,
              심사: <Badge code={data.approval_status} />,
              '승인 시각': time(data.approved_at),
              계정: <Badge code={data.account_status} />,
              근무: <Badge code={data.duty_status} />,
              '현재 차량': data.vehicle && `${data.vehicle.plate_number} · ${label(data.vehicle.taxi_type)} · ${data.vehicle.capacity}명`,
            }} />
          </section>
          <section className="card">
            <h2><Icon name="history" />이력</h2>
            <div className="tabs">
              {tabs.map((t) => <button key={t.name} className="tab" aria-pressed={t === tab} onClick={() => setTab(t)}>{t.name}</button>)}
            </div>
            <div key={tab.name}>{tab.view(path, operator)}</div>
          </section>
        </>
      )}
    </>
  )
}
