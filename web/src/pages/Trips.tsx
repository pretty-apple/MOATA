import type { Operator } from '../api/client.ts'
import { useSearch } from '../api/useSearch.ts'
import { Badge, Choice, Filter, List, Period } from '../components.tsx'
import { time } from '../labels.ts'

type Trip = {
  trip_id: string; trip_no: string; status: string; driver_id: string; plate_number: string; party_count: number; passenger_count: number
  assigned_at: string; started_at: string | null; ended_at: string | null
}

const STATUSES = ['ASSIGNED', 'IN_PROGRESS', 'COMPLETED', 'INTERRUPTED', 'CANCELED']

export default function Trips({ operator }: { operator: Operator }) {
  const { query, turn, onSearch } = useSearch()
  const canReadDriver = operator.permissions.includes('DRIVER_READ')
  return (
    <>
      <h1>운행 이력</h1>
      <p className="sub">운행 번호, 차량 번호, 기사 번호, 고객 번호나 ID로 운행을 찾습니다. 기간은 배정된 시각 기준입니다.</p>
      <Filter onSearch={onSearch}>
        <label>검색어<input name="keyword" maxLength={50} placeholder="T-0001, 차량 번호, D-0077" /></label>
        <Choice name="status" title="상태" codes={STATUSES} />
        <Period />
      </Filter>
      <section className="card">
        <List<Trip>
          key={turn}
          path="/trips"
          title="운행 목록"
          icon="taxi"
          query={query}
          columns={{
            '운행 번호': (t) => <a href={`#trips/${t.trip_id}`}>{t.trip_no}</a>,
            상태: (t) => <Badge code={t.status} />,
            기사: (t) => (canReadDriver ? <a href={`#drivers/${t.driver_id}`}>{t.driver_id}</a> : t.driver_id),
            '차량 번호': (t) => t.plate_number,
            일행: (t) => `${t.party_count}팀`,
            인원: (t) => `${t.passenger_count}명`,
            배정: (t) => time(t.assigned_at),
            출발: (t) => time(t.started_at),
            종료: (t) => time(t.ended_at),
          }}
        />
      </section>
    </>
  )
}
