import { useRef, useState } from 'react'
import { messageOf } from '../api/cases.ts'
import { request, type Operator } from '../api/client.ts'
import { REVERSED, timelineOf, type Party } from '../api/trip-display.ts'
import { Badge, Facts, Failed, Icon, Table } from '../components.tsx'
import { passenger, seconds, time } from '../labels.ts'

type Line = ReturnType<typeof timelineOf>

export default function TripParties({ tripId, status, operator }: { tripId: string; status: string; operator: Operator }) {
  const [items, setItems] = useState<Party[]>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const heading = useRef<HTMLHeadingElement>(null)

  async function load() {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      setItems((await request<{ items: Party[] }>('GET', `/trips/${encodeURIComponent(tripId)}/parties`)).items)
      heading.current?.focus()
    } catch (e) {
      setError(messageOf(e))
    } finally {
      setBusy(false)
    }
  }

  const line = items && timelineOf(items, status)
  return (
    <section className="card" aria-busy={busy}>
      <h2 ref={heading} tabIndex={-1}><Icon name="route" />일행과 이동 구간</h2>
      {error ? <Failed message={error} retry={() => void load()} /> : !line ? (
        <>
          <p className="sub">누르면 열람 기록이 남습니다.</p>
          <button aria-disabled={busy} onClick={() => void load()}>{busy ? '불러오고 있어요' : '일행과 이동 구간 보기'}</button>
        </>
      ) : line.parties.length === 0 ? <p className="sub">저장된 일행이 없습니다.</p> : (
        <>
          <Rides line={line} />
          {line.parties.map((party) => (
            <section key={party.trip_party_id} className={`party party-${party.letter}`}>
              <h3><Mark letter={party.letter} /> 일행 {party.letter}</h3>
              <Facts items={{
                '호출 ID': <a href={`#calls/${party.call_id}`}>{party.call_id}</a>,
                '대표 고객 ID': party.representative_customer_id,
                '주문 ID': party.order_id && operator.permissions.includes('PAYMENT_READ') ? <a href={`#orders/${party.order_id}`}>{party.order_id}</a> : party.order_id,
              }} />
              <Table
                name={`일행 ${party.letter} 승객`}
                icon="people"
                items={party.passengers}
                columns={{
                  승객: (p) => p.name,
                  상태: (p) => <Badge code={p.status} text={passenger(p.status)} />,
                  탑승: (p) => time(p.boarded_at),
                  하차: (p) => (p.alighted_at ? `${time(p.alighted_at)}${p.end === REVERSED ? ` (${REVERSED})` : ''}` : p.bar ? p.end : '-'),
                }}
              />
            </section>
          ))}
        </>
      )}
    </section>
  )
}

const Mark = ({ letter }: { letter: string }) => <span className="mark" aria-hidden="true">{letter}</span>

function Rides({ line }: { line: Line }) {
  return (
    <div className="rides" role="img" aria-label="승객별 이동 구간 그림. 같은 내용을 아래 일행별 표에서 읽을 수 있습니다.">
      {line.start && (
        <div className="ride">
          <span className="sub">탑승부터 하차까지</span>
          <div className="axis"><span>{time(line.start)}</span>{line.end !== line.start && <span>{time(line.end)}</span>}</div>
        </div>
      )}
      {line.parties.flatMap((party) => party.passengers.map((p) => (
        <div key={p.participant_id} className={`ride party-${party.letter}`}>
          <span><Mark letter={party.letter} /> {p.name}</span>
          <div>
            {p.bar && (
              <div className="track">
                <i className={p.bar.width === null ? 'open' : undefined} style={{ left: `${p.bar.left}%`, width: `${p.bar.width ?? 0}%` }} />
              </div>
            )}
            <span className="sub">{p.bar && p.boarded_at && `${seconds(p.boarded_at)} 탑승 · `}{p.bar && p.alighted_at && `${seconds(p.alighted_at)} `}{p.end}</span>
          </div>
        </div>
      )))}
    </div>
  )
}
