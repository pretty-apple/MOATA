import { useFetch } from '../api/useFetch.ts'
import { Facts, Failed } from '../components.tsx'
import { time } from '../labels.ts'

type Forecast = { waiting_passenger_count: number; wait_seconds: number; remaining_capacity: number } | null
type Zone = {
  event_venue_id: string; event_venue_name: string; pickup_zone_id: string; name: string; is_closed: boolean
  waiting_passenger_count: number | null; entering_vehicle_count: number | null; free_bay_count: number | null
  forecast_5m: Forecast; forecast_10m: Forecast
}

const count = (value: number | null | undefined, unit: string) => (value == null ? '-' : `${value.toLocaleString('ko-KR')}${unit}`)
const total = (values: (number | null | undefined)[], unit: string) =>
  values.some((value) => value == null) ? '-' : count(values.reduce<number>((sum, value) => sum + value!, 0), unit)
const forecast = (value: Forecast) => value ? `${count(value.waiting_passenger_count, '명')} · 약 ${Math.ceil(value.wait_seconds / 60)}분` : '-'

export default function Zones() {
  const { data: fresh, error, retry, reload, last } = useFetch<{ measured_at: string | null; zones: Zone[] }>('/pickup-zones')
  if (error) return <Failed message={error} retry={retry} />
  const data = fresh ?? last
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  const venues = [...new Set(data.zones.map((zone) => zone.event_venue_id))].map((id) => data.zones.filter((zone) => zone.event_venue_id === id))
  return (
    <>
      <h1>운영 현황</h1>
      <p className="sub">승차장별 실제 값과 5분·10분 뒤 예측을 봅니다. 값이 없으면 -로 보여요.</p>
      <p className="sub" role="status">가장 오래된 측정 시각 {time(data.measured_at)}</p>
      <button className="soft" onClick={reload}>새로고침</button>
      {venues.length === 0 && <section className="card">등록된 승차장이 없습니다.</section>}
      {venues.map((zones) => (
        <section key={zones[0].event_venue_id} className="card">
          <h2>{zones[0].event_venue_name}</h2>
          <Facts items={{
            '승차 대기': total(zones.map((z) => z.waiting_passenger_count), '명'),
            '진입 차량': total(zones.map((z) => z.entering_vehicle_count), '대'),
            '남은 정차 칸': total(zones.map((z) => z.free_bay_count), '칸'),
            '10분 뒤 예상 대기': total(zones.map((z) => z.forecast_10m?.waiting_passenger_count), '명'),
          }} />
          <div className="scroll" tabIndex={0} role="region" aria-label={`${zones[0].event_venue_name} 승차장`}>
            <table>
              <thead><tr>{['구역', '상태', '대기', '진입', '남은 칸', '5분 뒤', '10분 뒤'].map((name) => <th key={name} scope="col">{name}</th>)}</tr></thead>
              <tbody>
                {zones.map((z) => (
                  <tr key={z.pickup_zone_id}>
                    <td>{z.name}</td>
                    <td className={z.is_closed ? 'error' : undefined}>{z.is_closed ? '닫힘' : '운영 중'}</td>
                    <td>{count(z.waiting_passenger_count, '명')}</td>
                    <td>{count(z.entering_vehicle_count, '대')}</td>
                    <td className={z.free_bay_count === 0 ? 'error' : undefined}>{count(z.free_bay_count, '칸')}</td>
                    <td>{forecast(z.forecast_5m)}</td>
                    <td>{forecast(z.forecast_10m)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ))}
    </>
  )
}
