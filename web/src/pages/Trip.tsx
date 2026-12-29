import type { Operator } from '../api/client.ts'
import { poolOf, type Pool } from '../api/trip-display.ts'
import { useFetch } from '../api/useFetch.ts'
import { Facts, Failed } from '../components.tsx'
import { label, time } from '../labels.ts'
import TripParties from './TripParties.tsx'

type Stop = { sequence: number; kind: string; name: string; arrived_at: string | null }
type Detail = {
  trip_id: string; trip_no: string; status: string; driver_id: string; plate_number: string; party_count: number; passenger_count: number
  assigned_at: string; started_at: string | null; ended_at: string | null; shown_plate_number: string; registration_id: string
  interruption_reason: string | null; stops: Stop[]
}

const plain = (plate: string) => plate.replace(/\s/g, '')

function CurrentPlate({ driverId }: { driverId: string }) {
  const { data, error } = useFetch<{ items: { plate_number: string; valid_to: string | null }[] }>(`/drivers/${driverId}/vehicle-registrations?size=1`)
  if (error) return error
  if (!data) return '불러오고 있어요'
  const [latest] = data.items
  return latest && !latest.valid_to ? latest.plate_number : '-'
}

function PoolLink({ tripId }: { tripId: string }) {
  const { data, error, retry } = useFetch<{ items: Pool[] }>(`/pools?keyword=${encodeURIComponent(tripId)}`)
  if (error) return <Failed message={`합승 이력을 찾지 못했습니다. ${error}`} retry={retry} />
  const poolId = data && poolOf(data.items, tripId)
  return poolId && <p><a href={`#pools/${poolId}`}>합승 이력 보기</a></p>
}

export default function Trip({ id, operator }: { id: string; operator: Operator }) {
  const { data, error, retry } = useFetch<Detail>(`/trips/${encodeURIComponent(id)}`)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>

  const same = plain(data.plate_number) === plain(data.shown_plate_number)
  const canReadDriver = operator.permissions.includes('DRIVER_READ')
  return (
    <>
      {canReadDriver && <a href={`#drivers/${data.driver_id}`}>이 운행의 기사 보기</a>}
      <h1>운행 {data.trip_no}</h1>
      <section className="card narrow">
        <Facts items={{
          상태: label(data.status),
          일행: `${data.party_count}팀`,
          '탑승 인원': `${data.passenger_count}명`,
          배정: time(data.assigned_at),
          출발: time(data.started_at),
          종료: time(data.ended_at),
          '중단 사유': data.interruption_reason,
        }} />
        {data.party_count >= 2 && <PoolLink tripId={data.trip_id} />}
      </section>
      <section className="card narrow">
        <h2>차량 대조</h2>
        <p className={same ? 'ok' : 'error'}>{same ? '승객에게 안내한 차량과 등록된 차량이 같습니다.' : '승객에게 안내한 차량과 등록된 차량이 다릅니다.'}</p>
        <Facts items={{
          '승객에게 안내한 차량': data.shown_plate_number,
          '운행 때 등록된 차량': data.plate_number,
          ...(canReadDriver && { '지금 등록된 차량': <CurrentPlate driverId={data.driver_id} /> }),
        }} />
      </section>
      <section className="card narrow">
        <h2>정차 순서</h2>
        {data.stops.length === 0 ? <p className="sub">저장된 정차 기록이 없습니다.</p> : (
          <ol>{data.stops.map((s) => <li key={s.sequence}>{label(s.kind)} · {s.name} <span className="sub">{s.arrived_at ? `${time(s.arrived_at)} 도착` : '도착 전'}</span></li>)}</ol>
        )}
      </section>
      <TripParties tripId={data.trip_id} status={data.status} operator={operator} />
    </>
  )
}
