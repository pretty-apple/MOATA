import { label, passenger } from '../labels.ts'

export type Passenger = { participant_id: string; status: string; boarded_at: string | null; alighted_at: string | null }
export type Party = { trip_party_id: string; call_id: string; representative_customer_id: string | null; order_id: string | null; passengers: Passenger[] }
export type Pool = {
  pool_id: string; trip_id: string | null; driver_id: string | null; status: string; call_ids: string[]; proposed_at: string | null; matched_at: string | null
}

export const REVERSED = '시각 확인 필요'
const RUNNING = ['ASSIGNED', 'IN_PROGRESS']
const ms = (at: string) => new Date(at).getTime()
const boarding = (p: Passenger) => (p.status === 'NO_SHOW' ? null : p.boarded_at)
const isReversed = (p: Passenger) => !!p.boarded_at && !!p.alighted_at && ms(p.alighted_at) < ms(p.boarded_at)

function endOf(p: Passenger, tripStatus: string) {
  if (!boarding(p)) return passenger(p.status)
  if (isReversed(p)) return REVERSED
  if (p.alighted_at) return passenger('ALIGHTED')
  return RUNNING.includes(tripStatus) && p.status !== 'ALIGHTED' ? '탑승 중' : '하차 기록 없음'
}

export function timelineOf(items: Party[], tripStatus: string) {
  const times = items.flatMap((party) => party.passengers)
    .flatMap((p) => (isReversed(p) ? [] : [boarding(p), boarding(p) && p.alighted_at]))
    .filter((at) => at !== null)
    .sort((a, b) => ms(a) - ms(b))
  const start = times[0] ?? null
  const end = times.at(-1) ?? null
  const span = start && end ? ms(end) - ms(start) : 0
  const percent = (from: string, to: string) => (span ? ((ms(to) - ms(from)) / span) * 100 : 0)
  let count = 0
  return {
    start,
    end,
    parties: items.map((party, i) => ({
      ...party,
      letter: String.fromCharCode(65 + i),
      passengers: party.passengers.map((p) => {
        const from = boarding(p)
        return {
          ...p,
          name: `승객 ${++count}`,
          end: endOf(p, tripStatus),
          bar: start && from && !isReversed(p) ? { left: percent(start, from), width: p.alighted_at ? percent(from, p.alighted_at) : null } : null,
        }
      }),
    })),
  }
}

export function sharedTime(seconds: number | null) {
  if (seconds === null) return '확인되지 않음'
  if (seconds < 1) return '1초 미만'
  const parts = [[Math.floor(seconds / 3600), '시간'], [Math.floor(seconds / 60) % 60, '분'], [seconds % 60, '초']] as const
  return parts.filter(([value]) => value > 0).map(([value, unit]) => `${value}${unit}`).join(' ')
}

export const decisionText = (decision: string | null, poolStatus: string) =>
  decision ? label(decision) : ['COMPLETED', 'CLOSED'].includes(poolStatus) ? '응답 없음' : '응답 전'

export const poolOf = (pools: Pick<Pool, 'pool_id' | 'trip_id'>[], tripId: string) => pools.find((pool) => pool.trip_id === tripId)?.pool_id ?? null
