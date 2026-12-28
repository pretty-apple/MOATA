import { useFetch } from '../api/useFetch.ts'
import { Facts, Failed, Table } from '../components.tsx'
import { time } from '../labels.ts'
import WaitingChart, { type Trend } from './WaitingChart.tsx'

type Forecast = { waiting_passenger_count: number; wait_seconds: number; remaining_capacity: number } | null
type Zone = {
  event_venue_id: string; event_venue_name: string; pickup_zone_id: string; name: string; is_closed: boolean
  waiting_passenger_count: number | null; entering_vehicle_count: number | null; free_bay_count: number | null
  forecast_5m: Forecast; forecast_10m: Forecast
}

type Accuracy = { model_ver: string; horizon_min: number; sample_count: number; mean_abs_error: number; mean_error: number; unchanged_abs_error: number; last_as_of: string }

const count = (value: number | null | undefined, unit: string) => (value == null ? '-' : `${value.toLocaleString('ko-KR')}${unit}`)
const total = (values: (number | null | undefined)[], unit: string) =>
  values.some((value) => value == null) ? '-' : count(values.reduce<number>((sum, value) => sum + value!, 0), unit)
const forecast = (value: Forecast) => value ? `${count(value.waiting_passenger_count, '명')} · 약 ${Math.ceil(value.wait_seconds / 60)}분` : '-'

export default function Zones() {
  const { data: fresh, error, retry, reload, last } = useFetch<{ measured_at: string | null; zones: Zone[] }>('/pickup-zones')
  const trends = useFetch<{ items: Trend[] }>('/pickup-zones/trends')
  const accuracy = useFetch<{ hours: number; items: Accuracy[] }>('/forecasts/accuracy')
  if (error) return <Failed message={error} retry={retry} />
  const data = fresh ?? last
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  const venues = [...new Set(data.zones.map((zone) => zone.event_venue_id))].map((id) => data.zones.filter((zone) => zone.event_venue_id === id))
  return (
    <>
      <h1>운영 현황</h1>
      <p className="sub">승차장별 실제 값과 5분·10분 뒤 예측을 봅니다. 값이 없으면 -로 보여요.</p>
      <p className="sub" role="status">가장 오래된 측정 시각 {time(data.measured_at)}</p>
      <button className="soft" onClick={() => [{ reload }, trends, accuracy].forEach((one) => one.reload())}>새로고침</button>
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
          <h2 className="tab-row">대기 인원 추이</h2>
          {trends.error ? <Failed message={trends.error} retry={trends.retry} />
            : trends.data ? <WaitingChart trend={trends.data.items.find((one) => one.event_venue_id === zones[0].event_venue_id)} />
              : <p aria-busy="true">불러오고 있어요</p>}
          <h2 className="tab-row">승차장별 현황</h2>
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
      <section className="card">
        <h2>예측 모델별 오차</h2>
        <p className="sub">최근 24시간의 예측을 그 시각의 실제 인원과 비교했습니다. 평균 오차가 &lsquo;그대로라고 볼 때&rsquo;보다 작아야 모델을 쓸 이유가 있습니다.</p>
        {accuracy.error ? <Failed message={accuracy.error} retry={accuracy.retry} /> : accuracy.data ? (
          <Table<Accuracy>
            name="예측 모델별 오차" items={accuracy.data.items}
            columns={{
              모델: (a) => a.model_ver, 예측: (a) => `${a.horizon_min}분 뒤`, '비교한 횟수': (a) => count(a.sample_count, '번'),
              '평균 오차': (a) => <strong className={a.mean_abs_error > a.unchanged_abs_error ? 'error' : undefined}>{a.mean_abs_error}명</strong>,
              '그대로라고 볼 때': (a) => `${a.unchanged_abs_error}명`,
              치우침: (a) => (a.mean_error === 0 ? '없음' : `${Math.abs(a.mean_error)}명 ${a.mean_error > 0 ? '많게' : '적게'} 예측`),
              '마지막 예측': (a) => time(a.last_as_of),
            }}
          />
        ) : <p aria-busy="true">불러오고 있어요</p>}
      </section>
    </>
  )
}
