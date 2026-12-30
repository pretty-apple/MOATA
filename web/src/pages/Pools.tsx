import type { Operator } from '../api/client.ts'
import { decisionText, sharedTime, type Pool } from '../api/trip-display.ts'
import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Back, Badge, Choice, Facts, Failed, Filter, Icon, List, Period, Table } from '../components.tsx'
import { time } from '../labels.ts'

type Detail = Pool & {
  consents: { call_id: string; decision: string | null; replied_at: string | null }[]
  shared_started_at: string | null; shared_ended_at: string | null; shared_seconds: number | null; policy_id: string | null
}

const STATUSES = ['PROPOSED', 'MATCHED', 'COMPLETED', 'CLOSED']
const tripLink = (id: string | null) => (id ? <a href={`#trips/${id}`}>{id}</a> : '-')
const callLink = (id: string) => <a href={`#calls/${id}`}>{id}</a>
const driverLink = (id: string | null, operator: Operator) => (id && operator.permissions.includes('DRIVER_READ') ? <a href={`#drivers/${id}`}>{id}</a> : id ?? '-')

export function Pools({ operator }: { operator: Operator }) {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <h1>합승 이력</h1>
      <p className="sub">합승 ID, 운행 번호나 ID, 호출 번호나 ID, 정책 ID로 찾습니다. 호출 번호는 C-를 빼고 숫자만 넣어 주세요. 기간은 제안된 시각 기준입니다.</p>
      <Filter onSearch={onSearch}>
        <label>검색어<input name="keyword" maxLength={50} placeholder="T-0001, 호출 번호 1042" /></label>
        <Choice name="status" title="상태" codes={STATUSES} />
        <Period />
      </Filter>
      <section className="card">
        <List<Pool>
          key={turn}
          path="/pools"
          title="합승 목록"
          icon="share"
          query={query}
          columns={{
            '합승 ID': (p) => <a href={`#pools/${p.pool_id}`}>{p.pool_id}</a>,
            상태: (p) => <Badge code={p.status} />,
            호출: (p) => (p.call_ids.length ? p.call_ids.map((id) => <div key={id}>{callLink(id)}</div>) : '-'),
            운행: (p) => tripLink(p.trip_id),
            기사: (p) => driverLink(p.driver_id, operator),
            제안: (p) => time(p.proposed_at),
            확정: (p) => time(p.matched_at),
          }}
        />
      </section>
    </>
  )
}

export function PoolDetail({ id, operator }: { id: string; operator: Operator }) {
  const { data, error, retry } = useFetch<Detail>(`/pools/${encodeURIComponent(id)}`)
  return (
    <>
      <Back to="#pools">합승 이력으로</Back>
      <h1>합승 상세</h1>
      {error ? <Failed message={error} retry={retry} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <>
          <div className="columns">
            <section className="card narrow">
              <h2><Icon name="share" />합승 정보 <Badge code={data.status} /></h2>
              <Facts items={{
                '합승 ID': data.pool_id,
                기사: driverLink(data.driver_id, operator),
                운행: tripLink(data.trip_id),
                '정책 ID': data.policy_id,
                제안: time(data.proposed_at),
                확정: time(data.matched_at),
              }} />
            </section>
            <section className="card narrow">
              <h2><Icon name="clock" />함께 탄 구간</h2>
              <Facts items={{
                시작: time(data.shared_started_at),
                종료: time(data.shared_ended_at),
                '함께 탄 시간': sharedTime(data.shared_seconds),
              }} />
            </section>
          </div>
          <section className="card">
            <h2><Icon name="check" />일행별 대표 동의</h2>
            <Table
              name="일행별 대표 동의"
              items={data.consents}
              columns={{
                호출: (c) => callLink(c.call_id),
                응답: (c) => decisionText(c.decision, data.status),
                '응답 시각': (c) => time(c.replied_at),
              }}
            />
          </section>
        </>
      )}
    </>
  )
}
