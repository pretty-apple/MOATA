import type { FormEvent } from 'react'
import { useFetch } from '../api/useFetch.ts'
import { Back, Badge, Facts, Failed, Icon, Table } from '../components.tsx'
import { label, time, won } from '../labels.ts'
import type { OrderDetail, Share } from './Orders.tsx'

type Meter = { base_krw: number; base_meters: number; step_krw: number; step_meters: number; step_seconds: number }
type Rule = { eligibility: unknown; fare_rule: { meters?: Record<string, Meter>; cancel_fee_krw?: number } }
type Version = Rule & {
  policy_id: string; name: string; version: number; region: string; valid_from: string; valid_to: string | null
  discount_rate: number | null; driver_bonus_rate: number | null
}
type Applied = Rule & {
  call_id: string; requested_at: string; cap_krw: number | null; policy_id: string; policy_name: string; version: number; region: string
  valid_from: string; valid_to: string | null
  conditions: {
    mode: string; headcount: number | null; taxi_type: string | null; gender_rule: string | null; max_party_size: number | null
    walk_limit_minutes: number | null; wait_limit_minutes: number | null; detour_limit_minutes: number | null
  }
}
const unit = (value: number | null, name: string) => (value === null ? null : `${value}${name}`)
const percent = (rate: number | null) => unit(rate === null ? null : Math.round(rate * 1000) / 10, '%')

export default function Policy({ id }: { id: string | undefined }) {
  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const found = String(new FormData(event.currentTarget).get('call_id')).trim()
    if (found) window.location.hash = `policies/${encodeURIComponent(found)}`
  }
  const callId = id && decodeURIComponent(id)
  return (
    <>
      <h1>적용 정책 조회</h1>
      <p className="sub">지금 정책이 바뀌어도, 호출을 신청할 때 적용된 요금과 탑승 조건을 보여 줍니다.</p>
      <form className="filter" onSubmit={search}>
        <label>호출 ID<input name="call_id" maxLength={50} required defaultValue={callId} /></label>
        <button><Icon name="search" />조회</button>
      </form>
      {callId && <Found callId={callId} />}
    </>
  )
}

function Found({ callId }: { callId: string }) {
  const { data, error, retry } = useFetch<Applied>(`/calls/${encodeURIComponent(callId)}/fare-policy`)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  const c = data.conditions
  return (
    <>
      <div className="columns">
        <section className="card">
          <h2><Icon name="sliders" />신청할 때의 조건</h2>
          <Facts items={{
            '신청 시각': time(data.requested_at), 지역: data.region, '탑승 유형': label(c.mode), 인원: unit(c.headcount, '명'), 차종: label(c.taxi_type),
            '동승 성별': label(c.gender_rule), '최대 인원': unit(c.max_party_size, '명'), '최대 도보 시간': unit(c.walk_limit_minutes, '분'),
            '최대 대기 시간': unit(c.wait_limit_minutes, '분'), '허용 우회 시간': unit(c.detour_limit_minutes, '분'),
          }} />
        </section>
        <section className="card">
          <h2><Icon name="receipt" />적용된 정책</h2>
          <Facts items={{
            정책: `${data.policy_name} ${data.version}판`, '정책 ID': <a href={`#fare-policies/${encodeURIComponent(data.policy_id)}`}>{data.policy_id}</a>,
            '적용 기간': `${time(data.valid_from)} ~ ${data.valid_to ? time(data.valid_to) : '계속'}`,
            '일행 요금 상한': won(data.cap_krw), ...(data.fare_rule.cancel_fee_krw != null && { '취소 수수료': won(data.fare_rule.cancel_fee_krw) }),
          }} />
          <Rules rule={data} />
        </section>
      </div>
      <CallOrder callId={callId} />
    </>
  )
}

function Rules({ rule: { fare_rule, eligibility } }: { rule: Rule }) {
  return (
    <>
      {fare_rule.meters && (
        <Table<[string, Meter]>
          name="미터 요금" items={Object.entries(fare_rule.meters)}
          columns={{
            차종: ([type]) => label(type), 기본요금: ([, m]) => `${won(m.base_krw)} (${m.base_meters.toLocaleString('ko-KR')}m까지)`,
            추가요금: ([, m]) => `${m.step_meters}m 또는 ${m.step_seconds}초마다 ${won(m.step_krw)}`,
          }}
        />
      )}
      <details><summary>저장된 규칙 원문</summary><pre>{JSON.stringify({ fare_rule, eligibility }, null, 2)}</pre></details>
    </>
  )
}

/** 정책 한 판. 어느 호출에 적용됐는지와 상관없이 저장된 그대로 보여 준다. */
export function PolicyVersion({ id }: { id: string }) {
  const { data, error, retry } = useFetch<Version>(`/policies/${encodeURIComponent(decodeURIComponent(id))}`)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  return (
    <>
      <Back to="#policies">적용 정책 조회</Back>
      <h1>{data.name} {data.version}판</h1>
      <section className="card narrow">
        <h2><Icon name="sliders" />정책 내용</h2>
        <Facts items={{
          '정책 ID': data.policy_id, 지역: data.region, '적용 시작': time(data.valid_from), '적용 끝': data.valid_to ? time(data.valid_to) : '계속',
          '승객 할인율': percent(data.discount_rate), '기사 추가 지급률': percent(data.driver_bonus_rate),
          ...(data.fare_rule.cancel_fee_krw != null && { '취소 수수료': won(data.fare_rule.cancel_fee_krw) }),
        }} />
        <Rules rule={data} />
      </section>
    </>
  )
}

function CallOrder({ callId }: { callId: string }) {
  const { data, error, retry } = useFetch<{ items: { order_id: string }[] }>(`/orders?size=1&keyword=${encodeURIComponent(callId)}`)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  if (data.items.length === 0) return <section className="card"><h2><Icon name="receipt" />요금 적용 내역</h2><p className="sub">아직 정산된 주문이 없습니다.</p></section>
  return <Applied orderId={data.items[0].order_id} />
}

function Applied({ orderId }: { orderId: string }) {
  const { data, error, retry } = useFetch<OrderDetail>(`/orders/${orderId}`)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  const total = data.shares.reduce((sum: number, s: Share) => sum + s.amount_krw, 0)
  const isSame = total === data.final_fare_krw
  return (
    <section className="card">
      <h2><Icon name="receipt" />요금 적용 내역</h2>
      <Facts items={{ 주문: orderId, 상태: <Badge code={data.status} />, '요금 상한': won(data.agreed_cap_krw), '확정 청구액': won(data.final_fare_krw), '서비스가 부담한 금액': won(data.service_support_krw) }} />
      <p className="sum"><span>개인별 분담금 합계</span><strong>{data.shares.map((s) => won(s.amount_krw)).join(' + ')} = {won(total)}</strong></p>
      <p className={isSame ? 'ok' : 'error'}>{isSame ? '분담금 합계가 청구액과 같습니다.' : '분담금 합계가 청구액과 다릅니다.'}</p>
      <a href={`#orders/${orderId}`}>이 주문의 거래 내역 보기</a>
    </section>
  )
}
