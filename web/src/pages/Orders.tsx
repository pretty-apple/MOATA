import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError, request, type Operator } from '../api/client.ts'
import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Back, Badge, Choice, Facts, Failed, Filter, Icon, List, Period, Table, Timeline } from '../components.tsx'
import { label, payment, time, tone, won } from '../labels.ts'

type Summary = {
  order_id: string; trip_id: string; representative_customer_id: string | null; final_fare_krw: number; discount_krw: number
  approved_krw: number; refunded_krw: number; net_paid_krw: number; unpaid_krw: number; status: string; created_at: string
}
export type Share = {
  share_id: string; customer_id: string; amount_krw: number; effective_amount_krw: number; discount_krw: number
  net_paid_krw: number; status: string; is_billing_held: boolean; non_boarding_case_id: string | null; is_interrupted: boolean
}
export type OrderDetail = Summary & { agreed_cap_krw: number | null; service_support_krw: number; shares: Share[] }
export type Payment = {
  payment_id: string; share_id: string; customer_id: string; attempt_no: number; payment_type: string; amount_krw: number
  status: string; refundable_amount_krw: number; requested_at: string
  suggested_refund: { amount_krw: number; returns_benefits: boolean }
}
export type Transaction = { transaction_id: string; payment_id: string; order_id: string; kind: string; amount_krw: number; status: string; provider_ref: string | null; occurred_at: string }
type Breakdown = {
  segments: { sequence: number; meter_fare_krw: number; rider_count: number; party_amount_krw: number }[]
  subtotal_krw: number; booking_fee_krw: number; cap_adjustment_krw: number; final_fare_krw: number
}

export function Orders() {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <h1>주문·결제 내역</h1>
      <p className="sub">하나의 분담금에 여러 결제 시도가 연결됩니다. 승인된 금액만 합산합니다.</p>
      <Filter onSearch={onSearch}>
        <label>주문·운행·호출·회원 ID<input name="keyword" maxLength={50} placeholder="운행 번호 T-0001도 됩니다" /></label>
        <Choice name="status" title="상태" codes={['ESTIMATED', 'FINALIZED', 'BILLED', 'VOIDED']} />
        <Period />
        <label className="check"><input type="checkbox" name="is_check_required" value="true" />결과를 모르는 결제만</label>
      </Filter>
      <section className="card">
        <List<Summary>
          key={turn}
          path="/orders"
          title="주문 목록"
          icon="receipt"
          query={query}
          columns={{
            주문: (o) => <a href={`#orders/${o.order_id}`}>{o.order_id}</a>,
            생성: (o) => time(o.created_at),
            상태: (o) => <Badge code={o.status} />,
            청구액: (o) => won(o.final_fare_krw),
            할인: (o) => won(o.discount_krw),
            승인: (o) => won(o.approved_krw),
            환불: (o) => won(o.refunded_krw),
            미납: (o) => <span className={o.unpaid_krw ? 'error' : undefined}>{won(o.unpaid_krw)}</span>,
          }}
        />
      </section>
    </>
  )
}

function Recheck({ paymentId, onDone }: { paymentId: string; onDone: () => void }) {
  const [busy, setBusy] = useState(false)
  const [taskId, setTaskId] = useState('')
  const [error, setError] = useState('')
  const key = useRef(crypto.randomUUID())

  async function send() {
    setBusy(true)
    setError('')
    try {
      const task = await request<{ task_id: string }>('POST', `/payments/${encodeURIComponent(paymentId)}/rechecks`, { reason: '승인 결과 다시 조회' }, key.current)
      key.current = crypto.randomUUID()
      setTaskId(task.task_id)
      onDone()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <button className="link" disabled={busy} onClick={() => void send()}>승인 결과 다시 조회</button>
      {taskId && <span role="status"> 접수했습니다. <a href={`#tasks/${taskId}`}>결과 보기</a></span>}
      {error && <span role="alert" className="error"> {error}</span>}
    </>
  )
}

function HoldDecision({ share, onDone }: { share: Share; onDone: () => void }) {
  const [decision, setDecision] = useState<'CHARGE' | 'VOID'>(share.is_billing_held ? 'CHARGE' : 'VOID')
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const sent = useRef({ body: '', key: '' })

  async function send(event: FormEvent) {
    event.preventDefault()
    const body = { decision, reason: reason.trim() }
    const text = JSON.stringify(body)
    if (sent.current.body !== text) sent.current = { body: text, key: crypto.randomUUID() }
    setBusy(true)
    setError('')
    try {
      await request('POST', `/order-shares/${encodeURIComponent(share.share_id)}/hold-decisions`, body, sent.current.key)
      onDone()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="card narrow decision" onSubmit={(event) => void send(event)}>
      <h2><Icon name="receipt" />{share.is_billing_held ? '청구 보류 처리' : share.non_boarding_case_id ? '미탑승 신고 처리' : '중단된 운행 처리'}</h2>
      <Facts items={{ 회원: share.customer_id, 분담금: won(share.amount_krw), '납부한 금액': won(share.net_paid_krw), '미탑승 신고 ID': share.non_boarding_case_id }} />
      <fieldset disabled={busy}>
        <legend>결정</legend>
        <div className="segment">
          {share.is_billing_held && (
            <label className="check"><input type="radio" name="decision" checked={decision === 'CHARGE'} onChange={() => setDecision('CHARGE')} />탑승 확인 · 다시 청구</label>
          )}
          <label className="check"><input type="radio" name="decision" checked={decision === 'VOID'} onChange={() => setDecision('VOID')} />청구 취소 · 0원으로 바꾸고 환불</label>
        </div>
      </fieldset>
      <label>확인한 근거<textarea value={reason} maxLength={500} rows={3} required disabled={busy} onChange={(event) => setReason(event.target.value)} /></label>
      {decision === 'VOID' && <p className="warn">되돌릴 수 없습니다. 이미 낸 금액은 전액 환불을 접수합니다.</p>}
      {error && <p role="alert" className="error">{error}</p>}
      <button className={decision === 'VOID' ? 'danger' : undefined} disabled={busy || !reason.trim()}>{busy ? '저장하고 있어요' : '결정 저장'}</button>
    </form>
  )
}

export function Order({ id, operator }: { id: string; operator: Operator }) {
  const path = `/orders/${encodeURIComponent(id)}`
  const order = useFetch<OrderDetail>(path)
  const payments = useFetch<{ items: Payment[] }>(`${path}/payments`)
  const breakdown = useFetch<Breakdown>(`${path}/fare-breakdown`)
  const transactions = useFetch<{ items: Transaction[]; total_count: number }>(`/transactions?size=100&order_id=${encodeURIComponent(id)}`)
  const all = [order, payments, breakdown, transactions]
  const reload = () => all.forEach((one) => one.reload())
  const isWaiting = payments.data?.items.some((p) => p.status === 'PENDING' || p.status === 'CHECKING')
  const latest = useRef(reload)
  useEffect(() => {
    latest.current = reload
  })
  useEffect(() => {
    if (!isWaiting) return
    const timer = setInterval(() => latest.current(), 5000)
    return () => clearInterval(timer)
  }, [isWaiting])

  const failed = all.find((one) => one.error)
  if (failed) return <Failed message={failed.error!} retry={() => all.forEach((one) => one.retry())} />
  if (!order.data || !payments.data || !breakdown.data || !transactions.data) return <p aria-busy="true">불러오고 있어요</p>
  const o = order.data
  const b = breakdown.data
  const total = o.shares.reduce((sum, s) => sum + s.amount_krw, 0)
  const held = o.shares.some((s) => s.is_billing_held)
  return (
    <>
      <Back to="#orders">주문 목록</Back>
      <div className="head">
        <div>
          <h1>주문 {o.order_id}</h1>
          <p className="sub">
            {label(o.status)} · {time(o.created_at)}
            {operator.permissions.includes('TRIP_READ') && <> · <a href={`#trips/${o.trip_id}`}>이 주문의 운행 보기</a></>}
          </p>
        </div>
        <button className="soft" onClick={reload}><Icon name="refresh" />새로고침</button>
      </div>
      <div className="columns">
        <section className="card">
          <h2><Icon name="receipt" />금액 <Badge code={o.status} /></h2>
          <dl className="amounts">
            <div><dt>최종 청구액</dt><dd>{won(o.final_fare_krw)}</dd></div>
            <div><dt>납부한 금액</dt><dd className="ok">{won(o.net_paid_krw)}</dd></div>
            <div><dt>남은 금액</dt><dd className={o.unpaid_krw ? 'error' : undefined}>{won(o.unpaid_krw)}</dd></div>
          </dl>
          <Facts items={{ '쿠폰·포인트': won(o.discount_krw), 승인: won(o.approved_krw), 환불: won(o.refunded_krw) }} />
          {held && <p className="warn">청구를 보류한 분담금이 있습니다. 남은 금액에는 넣지 않았습니다.</p>}
        </section>
        <section className="card">
          <h2><Icon name="sliders" />요금 근거</h2>
          <Facts items={{
            ...Object.fromEntries(b.segments.map((s) => [`${s.sequence}구간 ${won(s.meter_fare_krw)} (탄 사람 ${s.rider_count}명)`, won(s.party_amount_krw)])),
            '구간 합계': won(b.subtotal_krw), '예약료·동승 호출료': won(b.booking_fee_krw),
            '일행 요금 상한': won(o.agreed_cap_krw), '상한을 넘어 서비스가 부담': won(b.cap_adjustment_krw), '최종 청구액': won(b.final_fare_krw),
          }} />
        </section>
      </div>
      <section className="card">
        <h2><Icon name="people" />개인별 분담금</h2>
        <Table<Share>
          name="개인별 분담금" icon="people" items={o.shares}
          columns={{
            회원: (s) => s.customer_id, 분담금: (s) => won(s.amount_krw), 할인: (s) => won(s.discount_krw), '정정 후 금액': (s) => won(s.effective_amount_krw), '납부한 금액': (s) => won(s.net_paid_krw),
            상태: (s) => <Badge code={s.status} text={`${label(s.status)}${s.is_billing_held ? ' (청구 보류)' : ''}`} />,
          }}
        />
        <p className={total === o.final_fare_krw ? 'ok' : 'error'}>
          분담금 합계 {won(total)}{total === o.final_fare_krw ? '이 최종 청구액과 같습니다.' : `이 최종 청구액 ${won(o.final_fare_krw)}과 다릅니다.`}
        </p>
      </section>
      {operator.permissions.includes('PAYMENT_WRITE') && o.shares
        .filter((s) => s.status !== 'VOIDED' && (s.is_billing_held || s.non_boarding_case_id || s.is_interrupted))
        .map((s) => <HoldDecision key={`${s.share_id}-${s.is_billing_held}`} share={s} onDone={reload} />)}
      <section className="card">
        <h2><Icon name="card" />결제 시도</h2>
        <Table<Payment>
          name="결제 시도" icon="card" items={payments.data.items}
          columns={{
            요청: (p) => time(p.requested_at), 회원: (p) => p.customer_id,
            '결제 ID': (p) => <a href={`#refund/${p.payment_id}`}>{p.payment_id}</a>,
            시도: (p) => `${p.attempt_no}번째 · ${label(p.payment_type)}`, 금액: (p) => won(p.amount_krw),
            상태: (p) => <Badge code={p.status} text={payment(p.status)} />, '환불 가능': (p) => won(p.refundable_amount_krw), '계산한 환불': (p) => won(p.suggested_refund.amount_krw),
            처리: (p) => (p.status === 'PENDING' || p.status === 'CHECKING') && operator.permissions.includes('PAYMENT_WRITE')
              ? <Recheck paymentId={p.payment_id} onDone={reload} /> : '-',
          }}
        />
      </section>
      <section className="card">
        <h2><Icon name="history" />결제사 거래</h2>
        {transactions.data.items.length === 0 ? <p className="sub">없습니다.</p> : (
          <Timeline items={transactions.data.items.map((t) => ({
            at: time(t.occurred_at),
            title: `${label(t.kind)} ${won(t.amount_krw)} · ${label(t.status)}`,
            sub: <>거래 <a href={`#transactions/${encodeURIComponent(t.transaction_id)}`}>{t.transaction_id}</a> · 결제 {t.payment_id} · 결제사 번호 {t.provider_ref ?? '-'}</>,
            look: tone(t.status),
          }))} />
        )}
        {transactions.data.total_count > transactions.data.items.length && <p className="sub">최근 100건만 보입니다.</p>}
      </section>
    </>
  )
}
