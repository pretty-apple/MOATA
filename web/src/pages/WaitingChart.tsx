import { useState, type PointerEvent } from 'react'

export type Trend = {
  event_venue_id: string
  actual: { measured_at: string; waiting_passenger_count: number }[]
  forecast: { horizon_min: number; as_of: string; waiting_passenger_count: number }[]
}
type Point = { at: number; waiting: number; isForecast: boolean }

const [W, H, LEFT, RIGHT, TOP, BOTTOM] = [520, 250, 34, 30, 28, 28]
const MINUTE = 60_000
const clock = (at: number) => new Date(at).toLocaleTimeString('ko-KR', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })

function niceTop(max: number) {
  const size = 10 ** Math.floor(Math.log10(Math.max(max, 4) / 4))
  const step = [1, 2, 5, 10].map((n) => n * size).find((n) => n * 4 >= max && Number.isInteger(n)) ?? 10 * size
  return step * 4
}

/** 지난 30분의 실제 인원과 5분·10분 뒤 예측. 모든 구역을 더한 값이다. */
export default function WaitingChart({ trend }: { trend: Trend | undefined }) {
  const [near, setNear] = useState<Point>()
  const actual: Point[] = (trend?.actual ?? []).map((p) => ({ at: Date.parse(p.measured_at), waiting: p.waiting_passenger_count, isForecast: false }))
  const forecast: Point[] = (trend?.forecast ?? []).map((p) => ({ at: Date.parse(p.as_of) + p.horizon_min * MINUTE, waiting: p.waiting_passenger_count, isForecast: true }))
  if (actual.length < 2) return <p className="sub">대기 인원 기록이 2분치 이상 쌓이면 추이가 보입니다.</p>

  const points = [...actual, ...forecast]
  const now = actual[actual.length - 1]
  const from = actual[0].at
  const to = Math.max(...points.map((p) => p.at))
  const top = niceTop(Math.max(...points.map((p) => p.waiting)))
  const x = (at: number) => LEFT + ((at - from) / (to - from)) * (W - LEFT - RIGHT)
  const y = (waiting: number) => TOP + (1 - waiting / top) * (H - TOP - BOTTOM)
  // 빠진 분은 잇지 않는다. 이으면 재지 않은 값을 잰 것처럼 보인다
  const line = actual.map((p, i) => `${i && p.at - actual[i - 1].at <= 1.5 * MINUTE ? 'L' : 'M'}${x(p.at)},${y(p.waiting)}`).join('')
  const areas = line.split('M').slice(1).map((part) => `M${part}V${H - BOTTOM}H${part.split(',')[0]}Z`)
  const next = [now, ...forecast].map((p, i) => `${i ? 'L' : 'M'}${x(p.at)},${y(p.waiting)}`).join('')

  function move(event: PointerEvent<SVGSVGElement>) {
    const box = event.currentTarget.getBoundingClientRect()
    const mouse = ((event.clientX - box.left) / box.width) * W
    setNear(points.reduce((best, p) => (Math.abs(x(p.at) - mouse) < Math.abs(x(best.at) - mouse) ? p : best)))
  }
  const name = (p: Point) => (p.isForecast ? '예측' : '실제')
  return (
    <>
      <p className="legend">
        <span><svg viewBox="0 0 24 8" aria-hidden="true"><path d="M0,4H24" className="actual" /></svg>실제</span>
        <span><svg viewBox="0 0 24 8" aria-hidden="true"><path d="M0,4H24" className="forecast" strokeDasharray="5 4" /></svg>예측</span>
      </p>
      <div className="chart">
        <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`대기 인원 추이. 지금 ${now.waiting}명${forecast.map((p) => `, ${clock(p.at)} 예측 ${p.waiting}명`).join('')}`}
          onPointerMove={move} onPointerLeave={() => setNear(undefined)}>
          <defs>
            <linearGradient id="area" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0" stopColor="var(--primary)" stopOpacity="0.18" />
              <stop offset="1" stopColor="var(--primary)" stopOpacity="0" />
            </linearGradient>
          </defs>
          {forecast.length > 0 && <rect className="ahead" x={x(now.at)} y={TOP} width={x(to) - x(now.at)} height={H - TOP - BOTTOM} rx="12" />}
          {[0, 1, 2, 3, 4].map((i) => (
            <g key={i}>
              <path d={`M${LEFT},${y((top / 4) * i)}H${W - RIGHT}`} className="grid" />
              <text x={LEFT - 8} y={y((top / 4) * i) + 4} textAnchor="end">{(top / 4) * i}</text>
            </g>
          ))}
          <text x={x(from)} y={H - 8}>{clock(from)}</text>
          <text x={x(now.at)} y={H - 8} textAnchor="middle">{clock(now.at)}</text>
          {forecast.length > 0 && <text x={x(to)} y={H - 8} textAnchor="middle">{clock(to)}</text>}
          {near && <path d={`M${x(near.at)},${TOP}V${H - BOTTOM}`} className="near" />}
          {areas.map((d) => <path key={d} d={d} className="area" />)}
          <path d={line} fill="none" className="actual" strokeWidth="3" strokeLinejoin="round" />
          {forecast.length > 0 && <path d={next} fill="none" className="forecast" strokeWidth="3" strokeDasharray="7 6" />}
          {[now, ...forecast].map((p) => (
            <g key={p.at}>
              <circle cx={x(p.at)} cy={y(p.waiting)} r="6" className={p.isForecast ? 'forecast' : 'actual'} strokeWidth="2" />
              <text className="value" x={x(p.at)} y={y(p.waiting) - 10} textAnchor="middle">{p.waiting}명</text>
            </g>
          ))}
          {near && <circle cx={x(near.at)} cy={y(near.waiting)} r="6" className={near.isForecast ? 'forecast' : 'actual'} strokeWidth="2" />}
        </svg>
        {near && <div className="tip" style={{ left: `${Math.min(88, Math.max(12, (x(near.at) / W) * 100))}%` }}>{clock(near.at)} {name(near)} <strong>{near.waiting}명</strong></div>}
      </div>
      <details>
        <summary>표로 보기</summary>
        <table>
          <thead><tr><th scope="col">시각</th><th scope="col">구분</th><th scope="col">대기</th></tr></thead>
          <tbody>{points.map((p) => <tr key={`${p.at}${p.isForecast}`}><td>{clock(p.at)}</td><td>{name(p)}</td><td>{p.waiting}명</td></tr>)}</tbody>
        </table>
      </details>
    </>
  )
}
