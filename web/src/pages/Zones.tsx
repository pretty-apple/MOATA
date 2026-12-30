import { Fragment } from 'react'
import { useFetch } from '../api/useFetch.ts'
import { Failed, Icon, Table, Title } from '../components.tsx'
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

function ZoneTable({ zones }: { zones: Zone[] }) {
  const most = Math.max(1, ...zones.map((z) => z.waiting_passenger_count ?? 0))
  const full = zones.filter((z) => z.free_bay_count === 0)
  return (
    <>
      <div className="scroll" tabIndex={0} role="region" aria-label={`${zones[0].event_venue_name} 승차장`}>
        <table className="zones">
          <thead><tr>{['구역', '대기', '진입', '남은 칸'].map((name) => <th key={name} scope="col">{name}</th>)}</tr></thead>
          <tbody>
            {zones.map((z) => (
              <Fragment key={z.pickup_zone_id}>
                <tr className={z.free_bay_count === 0 ? 'full' : undefined}>
                  <td className="first"><span className="letter" aria-hidden="true">{z.name.slice(0, 1)}</span>{z.name}</td>
                  <td><strong>{count(z.waiting_passenger_count, '명')}</strong></td>
                  <td>{count(z.entering_vehicle_count, '대')}</td>
                  <td className={z.free_bay_count === null ? undefined : z.free_bay_count === 0 ? 'error' : 'ok'}>{count(z.free_bay_count, '칸')}</td>
                </tr>
                <tr className={z.free_bay_count === 0 ? 'level full' : 'level'}>
                  <td colSpan={4}>
                    <span className="meter" aria-hidden="true"><i style={{ width: `${((z.waiting_passenger_count ?? 0) / most) * 100}%` }} /></span>
                    <span className={z.is_closed ? 'error' : 'sub'}>{z.is_closed ? '닫힘' : '운영 중'}</span>
                    <span className="sub"> · 5분 뒤 {forecast(z.forecast_5m)} · 10분 뒤 {forecast(z.forecast_10m)}</span>
                  </td>
                </tr>
              </Fragment>
            ))}
          </tbody>
        </table>
      </div>
      {full.length > 0 && <p className="error">{full.map((z) => z.name).join(', ')}에 남은 정차 칸이 없습니다.</p>}
    </>
  )
}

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
      <div className="head">
        <div>
          <h1>운영 현황</h1>
          <p className="sub">승차장별 실제 값과 5분·10분 뒤 예측을 봅니다. 값이 없으면 -로 보여요.</p>
          <p className="sub" role="status">가장 오래된 측정 시각 {time(data.measured_at)}</p>
        </div>
        <button className="soft" onClick={() => [{ reload }, trends, accuracy].forEach((one) => one.reload())}><Icon name="refresh" />새로고침</button>
      </div>
      {venues.length === 0 && <section className="card">등록된 승차장이 없습니다.</section>}
      {venues.map((zones) => (
        <Fragment key={zones[0].event_venue_id}>
          <h2 className="venue">{zones[0].event_venue_name}</h2>
          <dl className="stats" aria-label={zones[0].event_venue_name}>
            {[
              { name: '승차 대기', icon: 'people', value: total(zones.map((z) => z.waiting_passenger_count), '명') },
              { name: '진입 차량', icon: 'taxi', value: total(zones.map((z) => z.entering_vehicle_count), '대') },
              { name: '남은 정차 칸', icon: 'pin', value: total(zones.map((z) => z.free_bay_count), '칸') },
              { name: '10분 뒤 예상 대기', icon: 'clock', value: total(zones.map((z) => z.forecast_10m?.waiting_passenger_count), '명') },
            ].map(({ name, icon, value }) => <div key={name}><dt><Icon name={icon} />{name}</dt><dd>{value}</dd></div>)}
          </dl>
          <div className="columns">
            <section className="card">
              <Title icon="history" title="대기 인원 추이" />
              {trends.error ? <Failed message={trends.error} retry={trends.retry} />
                : trends.data ? <WaitingChart trend={trends.data.items.find((one) => one.event_venue_id === zones[0].event_venue_id)} />
                  : <p aria-busy="true">불러오고 있어요</p>}
            </section>
            <section className="card">
              <Title icon="pin" title="승차장별 현황" />
              <ZoneTable zones={zones} />
            </section>
          </div>
        </Fragment>
      ))}
      <section className="card">
        <h2><Icon name="history" />예측 모델별 오차</h2>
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
